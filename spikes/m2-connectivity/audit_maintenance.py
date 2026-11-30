"""Bounded Scheduler work: reconcile expired executions, then flush outbox."""
import asyncio

class AuditMaintenance:
    def __init__(self,operations,outbox):
        self.operations,self.outbox=operations,outbox

    async def flush(self):
        # This internal job has no GA calls. A cancelled DB worker may finish
        # safely: each reconciliation checks lease owner in its own transaction.
        async with asyncio.timeout(55):
            reconciled=await asyncio.to_thread(self.operations.reconcile_expired,limit=100)
            result=await self.outbox.flush()
            return {'reconciled':reconciled,**result}
