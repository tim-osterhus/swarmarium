"""Participant-only link. The host origin already checked the named Access reviewer.
No enrollment or execution authority originates here. Route is disabled until armed.
"""
import hashlib,hmac,http.client,json,re,time
from werkzeug.wrappers import Response
PATH='/owner/v1/contributor'
PAIR='/v1/devices/pair'
READ='/v1/scoped/me'
PEER='/v1/scoped/peer'
def deny():
    return Response(b'{}',403,mimetype='application/json')
def error(status,code,message):
    return Response(json.dumps({'error':{'code':code,'message':message}}),status,mimetype='application/json')
def relay(req,review,deadline,route):
    try:
        now=time.time_ns()//1000000
        if not (route and review and review.locator==route['review'] and
                now<min(deadline,review.expires,route['expires']) and
                req.method=='POST' and req.path==PATH and not req.query_string and
                not req.headers.get('Origin') and req.mimetype=='application/octet-stream'
                and req.content_length):
            return deny()
        if req.content_length>route['body_bytes']+1024:
            return error(413,'TOO_LARGE','Over the %d byte limit of this connection'%route['body_bytes'])
        raw=req.get_data(cache=False)
        path,bearer,body=raw.split(b'\n',2)
        path=path.decode('ascii')
        if (path not in (PAIR,READ,PEER) or not re.fullmatch(rb'[a-zA-Z0-9_.~-]+',bearer)
            or not hmac.compare_digest(hashlib.sha256(bearer).hexdigest(),route['invite' if path==PAIR else 'peer'])
            or len(body)>route['body_bytes']):return deny()
    except Exception:return deny()
    # No arbitrary upstream, path parameters, forwarding headers, redirects or retries.
    conn=http.client.HTTPConnection('127.0.0.1',route['port'],timeout=20)
    try:
        conn.request('POST',path,body,{'Authorization':'Bearer '+bearer.decode('ascii'),'Content-Type':'application/json'})
        response=conn.getresponse()
        status,data=response.status,response.read()
        doc=json.loads(data)
        if status in (502,503,504) or not isinstance(doc,dict):raise ValueError()
    except (OSError,http.client.HTTPException,ValueError):
        # The authority may have acted. Only it can say so, so never call this a refusal.
        return error(503,'DISCONNECTED','The authority did not answer')
    finally:conn.close()
    if status in (200,202):
        if path==READ and not (doc.get('profile')=='participant' and doc.get('project_id')==route['project']
                               and doc.get('installation_id')==route['installation']):return deny()
    elif not 400<=status<600:return deny()
    return Response(data,status,mimetype='application/json')
