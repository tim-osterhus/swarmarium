"""Display-only wording for the creator connector. Never evidence of an actual launch."""
FRESH_MS=75000  # How long one report of the listener counts as current.
ORDER={
    'waiting':'Not started yet.',
    'unrouted':'Not routed.',
    'held':'On hold.',
    'running':'Running now.',
    'awaiting approval':'Running. It is waiting for the owner to answer a request in that thread.',
    'awaiting review':'Finished. Waiting for the independent review.',
    'review uncertain':'Finished. The review request could not be confirmed as delivered. It is not sent again automatically.',
    'uncertain':'Sent, but the result is not confirmed. It is kept as is and never sent again. The owner can reconcile it.',
    'paused':'On hold. The owner paused pickup.',
}
def order(state):
    return ' '.join(x for x in (ORDER.get(state['phase'],state['phase']),state.get('reason')) if x)
def describe(*,enabled,observation,remaining,expires_ms,now_ms,phases=()):
    """observation is 'current', 'stale' (listener running, last report old) or 'offline' (no listener)."""
    if not enabled:status='Pickup is paused by the owner.'
    elif type(expires_ms) is not int or expires_ms<=now_ms:status='Pickup is on hold until this access is renewed.'
    elif observation=='offline':status='The listener is offline. Orders are kept and picked up when it returns.'
    elif observation=='stale':status='The listener is running but its last report is old. Current activity is unknown.'
    elif remaining==0:status='The daily allowance is used. New orders wait for the next day.'
    else:
        count={p:list(phases).count(p) for p in ('running','awaiting approval','awaiting review','review uncertain','uncertain')}
        busy=', '.join(f'{n} {p}' for p,n in count.items() if n)
        status='Listening for new orders.'+(f' Now: {busy}.' if busy else '')
    return status
