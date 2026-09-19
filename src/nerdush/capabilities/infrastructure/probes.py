"""Protocol presence probes with complete agent output and finite IO deadlines."""

import asyncio
import re


class ServiceProbes:
    def __init__(self, *, snmp=None, connect=asyncio.open_connection, timeout=5):
        self.snmp, self.connect, self.timeout = snmp, connect, timeout

    async def tcp(self,address,port,*,agent=False):
        writer = None
        try:
            async with asyncio.timeout(self.timeout):
                reader,writer = await self.connect(address,port)
                if not agent:
                    return {'available':True,'port':port,'protocol_verified':False}
                output = (await reader.read()).decode('utf-8')
                sections = list(dict.fromkeys(re.findall(r'^<<<([^>]+)>>>',output,re.MULTILINE)))
                if not sections:
                    raise ValueError('invalid_agent_output')
                return {'available':True,'port':port,'sections':sections,'stdout':output,'truncated':False}
        except (ValueError,OSError,TimeoutError):
            return {'available':False,'port':port,'error':'probe_unavailable'}
        finally:
            if writer:
                writer.close()
                try:
                    await asyncio.wait_for(writer.wait_closed(),self.timeout)
                except (OSError,TimeoutError):
                    pass

    async def read(self,address):
        agent,netconf = await asyncio.gather(self.tcp(address,6556,agent=True),self.tcp(address,830))
        snmp = await self.snmp.probe_system(address) if self.snmp else {'available':False,'reason':'not_configured'}
        return {'address':address,'checkmk_agent':agent,'netconf':netconf,'snmp':snmp}
