"""Creator stdio endpoint for one owner home. Each action selects and revalidates one project binding."""
import os,sys
from pathlib import Path
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
os.umask(0o077)
root=Path(__file__).resolve().parent
sys.path.insert(0,str(root))
import queues
sys.path.insert(0,str(root/"activation"))
from display import dispatch,pickup
import json

app=FastMCP('Swarmarium')
read=ToolAnnotations(readOnlyHint=True,destructiveHint=False,openWorldHint=False)
write=ToolAnnotations(readOnlyHint=False,destructiveHint=False,openWorldHint=False,idempotentHint=True)

def run(project,method,**params):
    try:
        return queues.call(project,method,params)
    except Exception:
        raise ToolError('Unavailable or refused. Check project, request ownership, version and grant expiry.') from None

@app.tool(annotations=read)
def projects()->list[str]:
    """List active production queue names registered by the owner. Every client of this connector shares one creator identity."""
    found=[]
    for project in queues.names():
        try: run(project,'me')
        except ToolError: continue
        found.append(project)
    return found

@app.tool(annotations=read)
def me(project:str)->dict[str,object]:
    """Confirm the selected project, scoped identity, available actions and expiry."""
    info=run(project,'me')
    grant={"expires":info["expires_at_ms"]}
    return dict(info, queue='production', dispatch=dispatch(project,grant), identity_scope='shared-connector')

@app.tool(annotations=write)
def create_work_order(project:str,title:str,idempotency_key:str,description:str='',payload:dict|None=None)->dict[str,object]:
    """Submit a real order to the owner inbox. Start the title with a registered thread name, see me. payload is optional structured
    input for the worker and grants nothing. A list in payload.required_capabilities holds the order until its worker can prove each one.
    Reuse the key on retry. pickup says whether the order was routed. Never send secrets."""
    done=run(project,'create_work_order',title=title,description=description,idempotency_key=idempotency_key,
             **({'payload':payload} if payload is not None else {}))
    return dict(done,pickup=pickup(project,done['work_order_id']))

@app.tool(annotations=read)
def work_status(project:str,work_order_id:str)->dict[str,object]:
    """Get the version, review status, blocker and pickup state of one order created by this client."""
    return dict(run(project,'work_status',work_order_id=work_order_id),pickup=pickup(project,work_order_id))

@app.tool(annotations=write)
def request_worker(project:str,work_order_id:str,expected_version:int,builder_id:str,model:str,idempotency_key:str)->dict[str,object]:
    """Request a worker for owner approval. It expires with this access. An expired request does not stop normal pickup."""
    return run(project,'request_worker',work_order_id=work_order_id,expected_version=expected_version,
               builder_id=builder_id,model=model,idempotency_key=idempotency_key)

@app.tool(annotations=read)
def launch_status(project:str,launch_id:str)->dict[str,object]:
    """Read the state and expiry of a launch request this identity made."""
    return run(project,'launch_status',launch_id=launch_id)

@app.tool(annotations=ToolAnnotations(readOnlyHint=False,destructiveHint=True,openWorldHint=False,idempotentHint=True))
def cancel_launch(project:str,launch_id:str,idempotency_key:str)->dict[str,object]:
    """Request cancellation of this identity's existing launch request. Check status afterwards."""
    return run(project,'cancel_launch',launch_id=launch_id,idempotency_key=idempotency_key)

def operator_read(project,work_order_id,operation,**options):
    return run(project,operation,work_order_id=work_order_id,**options)

@app.tool(annotations=read)
def project_snapshot(project:str,work_order_id:str)->dict[str,object]:
    """Read the current state and revision for this exact authorized order."""
    return operator_read(project,work_order_id,'project_snapshot')

@app.tool(annotations=read)
def list_attention(project:str,work_order_id:str)->dict[str,object]:
    """List attention records for one authorized order."""
    return operator_read(project,work_order_id,'list_attention')

@app.tool(annotations=read)
def get_attention(project:str,work_order_id:str,reference:dict)->dict[str,object]:
    """Read the exact current attention reference from the briefing."""
    return operator_read(project,work_order_id,'get_attention',reference=reference)

@app.tool(annotations=read)
def list_activity(project:str,work_order_id:str,since:dict|None=None)->dict[str,object]:
    """Read changes after a cursor from this order. Check the cutoff before combining results."""
    return operator_read(project,work_order_id,'list_activity',since=since)

@app.tool(annotations=read)
def get_briefing(project:str,work_order_id:str,since:dict|None=None)->dict[str,object]:
    """Read this order's current briefing. A match alone does not prove pickup."""
    return operator_read(project,work_order_id,'get_briefing',since=since)

@app.tool(annotations=read)
def get_evidence(project:str,work_order_id:str,reference:dict)->dict[str,object]:
    """Read an authorized exact evidence reference after independent review."""
    return operator_read(project,work_order_id,'get_evidence',reference=reference)

if __name__=='__main__':app.run(transport="stdio")
