"""Authorized operator command surface for the ordinary V2 profiler."""

from dataclasses import asdict
import json
from nerdush.storage.redis import RedisError


class ProfileCommand:
    def __init__(self,profiler,timings):
        self.profiler, self.timings = profiler, timings

    def __call__(self,argument,thread):
        parts = argument.split() or ['status']
        try:
            if parts == ['status']:
                result = asdict(self.profiler.status())
            elif parts[0] == 'start' and len(parts) <= 2:
                result = asdict(self.profiler.start(parts[1] if len(parts)==2 else 'wall'))
            elif parts == ['stop']:
                value = self.profiler.stop()
                result = asdict(value) if value else {'status':'inactive'}
            elif parts[0] == 'top' and len(parts) <= 3:
                count = int(parts[1]) if len(parts)>1 else 30
                if not 1 <= count <= 500:
                    raise ValueError('invalid_profile_count')
                result = self.profiler.top(count,scope=parts[2] if len(parts)==3 else 'app')
            elif parts[0] == 'requests' and len(parts)<=2:
                result = self.timings.recent(thread,int(parts[1]) if len(parts)==2 else 10)
            else:
                raise ValueError('invalid_profile_command')
            return json.dumps(result,ensure_ascii=False,default=str,indent=2)
        except (ValueError,RuntimeError,OSError,RedisError):
            return 'Profile command unavailable. Usage: /system_profile [status|start [wall|cpu]|stop|top [N] [app|all]|requests [N]]'
