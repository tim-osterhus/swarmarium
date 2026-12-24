"""What one exact finished turn proves about the tools it used. Pure functions over what Codex reports. No I/O.

live_search  a completed web search with results, while the host's effective setting is live and not cached
playwright   a completed page interaction through the official Playwright MCP server, with the page it ended on
A shell command, a title, a prompt or a tool's name alone proves neither. Native Browser Control has no form this
transport reports in a way that can be confirmed, so it is never claimed, and Playwright is never reported as it.
"""
import hashlib,json,re
from datetime import datetime,timezone
from pathlib import PureWindowsPath
from urllib.parse import urlsplit,urlunsplit
KNOWN=('live_search','playwright')
INTERACTIONS=frozenset({'browser_click','browser_type','browser_fill_form','browser_select_option','browser_press_key','browser_drag','browser_check','browser_uncheck'})
# Personal preferences that change nothing about which tools a turn has. The model is compared by itself.
PREFERENCES=frozenset({'tui','notice','notify','history','projects','personality','file_opener','analytics','feedback',
                       'model','model_reasoning_effort','model_reasoning_summary','model_verbosity'})
def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':')).encode()).hexdigest()
def day(ms):return datetime.fromtimestamp(ms/1000,timezone.utc).date().isoformat()
def _official(server):
    """Whether an MCP entry runs the published Playwright server through a package runner. Its name in the settings proves nothing."""
    if not isinstance(server,dict) or server.get('enabled') is False or not isinstance(server.get('args',[]),list):return False
    words=[server.get('command'),*server.get('args',[])]
    if not all(isinstance(w,str) for w in words):return False
    if re.fullmatch(r'cmd(\.exe)?',PureWindowsPath(words[0]).name,re.I) and [w.lower() for w in words[1:2]]==['/c']:words=words[2:]
    if not words or not re.fullmatch(r'(npx|bunx)(\.cmd|\.exe)?',PureWindowsPath(words[0]).name,re.I):return False
    package=[w for w in words[1:] if w not in ('-y','--yes')][:1]  # Any other option first could run something else.
    return bool(package and re.fullmatch(r'@playwright/mcp(@[\w.^~-]+)?',package[0]))
def tools(config):
    """The effective settings that decide what a tool event means, and one digest over everything that affects tools."""
    servers=config.get('mcp_servers') or {}
    return dict(live=config.get('web_search')=='live',playwright=sorted(n for n,s in servers.items() if _official(s)),
                sha256=digest({k:v for k,v in config.items() if k not in PREFERENCES and v is not None}))
def call(item):
    """A digest of the request behind an event that may count, or None. Results can be long, so only history supplies them."""
    if not isinstance(item,dict) or not isinstance(item.get('id'),str):return None
    if item.get('type')=='webSearch' and (item.get('action') or {}).get('type')=='search':
        return digest(['webSearch',item.get('query'),item['action']])
    if item.get('type')=='mcpToolCall' and item.get('tool') in INTERACTIONS:
        return digest(['mcpToolCall',item.get('server'),item['tool'],item.get('arguments')])
def _web(url):
    """An address without its query and fragment, which can carry search words or tokens. None if it is not a web page."""
    if not isinstance(url,str) or re.search(r'\s',url):return None
    try:parts=urlsplit(url)
    except ValueError:return None
    if parts.scheme not in ('http','https') or not (parts.hostname or '').rstrip('.') or parts.username is not None:return None
    return urlunsplit((parts.scheme,parts.netloc,parts.path,'',''))
def _found(item,have):
    """(capability, [(address, record digest)], observation) for one item of the thread's own history, or None."""
    if call(item) is None:return None
    if item['type']=='webSearch':
        results=item.get('results') if isinstance(item.get('results'),list) else []
        links=dict.fromkeys((url,digest(r)) for r in results if isinstance(r,dict) and not r.get('error') and (url:=_web(r.get('url'))))
        if not have['live'] or not links or item.get('status','completed')!='completed':return None
        return 'live_search',list(links),dict(query_sha256=digest([item.get('query'),item['action']]))
    result=item.get('result')
    if item.get('server') not in have['playwright'] or item.get('status')!='completed' or item.get('error') or not isinstance(result,dict) or result.get('isError'):return None
    said='\n'.join(p['text'] for p in result.get('content') or [] if isinstance(p,dict) and isinstance(p.get('text'),str))
    # A page or its console can print the same lines. With more than one such section nobody can say which is the server's.
    pages=re.findall(r'^### Page(?: state)?\r?\n- Page URL: (\S+)\r?$',said,re.M)
    if len(pages)!=1 or not (url:=_web(pages[0])) or re.search(r'^### Error',said,re.M):return None
    record=digest(said)
    return 'playwright',[(url,record)],dict(record_sha256=record,interaction_sha256=digest([item['id'],item['tool'],item.get('arguments')]))
def actions(turn,have,seen,run,since,until):
    """Receipt actions for one completed turn. Each has the time this computer saw it, else the time Codex gives for the turn's end.

    That time counts only between since and until, both on this computer's clock.
    """
    end=turn.get('completedAt')
    end=end*1000 if type(end) is int and since<=end*1000<=until else None
    out=[]
    for item in turn['items']:
        try:found=_found(item,have)
        except (AttributeError,KeyError,TypeError,ValueError):continue  # A shape this version does not know proves nothing.
        if not found:continue
        tool,sources,observation=found
        live=seen.get(item['id'])
        if live and (live['run'],live['call'])!=(run,call(item)):continue  # History and the live event disagree.
        at=live['at_ms'] if live else end
        if at is None:continue  # No observed time. Never fill one in.
        out+=[dict(id=f"{item['id']}/{n}",tool=tool,at_ms=at,source=dict(url=url,dated=day(at),sha256=sha,kind='live'),observation=observation)
              for n,(url,sha) in enumerate(sources)]
    return out
