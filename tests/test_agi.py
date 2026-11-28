import base64, contextlib, io, json, sys, types
from pathlib import Path
from unittest.mock import patch
src=(Path(__file__).resolve().parents[1] / 'src' / 'sms-telegram-in.agi').read_text()
compile(src, 'patched.agi', 'exec')
BODY='GET FULL VARIABLE ${BASE64_ENCODE(${MESSAGE(body)})}\n'
std={
 'MESSAGE_DATA(X-SMS-From)':'12345','MESSAGE_DATA(X-SMS-To)':'+15555550199',
 'MESSAGE_DATA(X-SMS-Sim-Slot)':'0','MESSAGE_DATA(X-SMS-Received)':'2020-01-02T03:04:05Z',
 'MESSAGE_DATA(X-SMS-Id)':'in-synthetic','MESSAGE_DATA(X-SMS-Event)':'',
 'MESSAGE_DATA(X-SMS-Status)':'','MESSAGE_DATA(X-SMS-Reason)':'',
 'MESSAGE(from)':'fallback-from','MESSAGE(to)':'fallback-to',
}
class AGI(io.StringIO):
 def __init__(self,body,extras): self.body=body; self.vars=dict(std,**extras); self.pending=['agi_network: no\n','\n']; self.sent=[]
 def write(self,s):
  assert s.startswith('GET FULL VARIABLE ')
  assert not self.pending, self.pending
  if s==BODY:
   val=base64.b64encode(self.body.encode()).decode()
  else:
   expr=s[len('GET FULL VARIABLE ${'):-2]
   val=self.vars[expr]
  self.pending=['200 result=0\n' if val is None else '200 result=1 (%s)\n'%val]
  return len(s)
 def readline(self): return self.pending.pop(0)
 def new_socket(self,*args):
  target=self
  class S:
   def settimeout(self,x): assert x==8
   def connect(self,p): assert p=='/run/sms-telegram.sock'
   def sendall(self,payload): target.sent.append(json.loads(payload))
   def recv(self,n): return b'200'
   def close(self): pass
  return S()
def case(body, overrides=None):
 a=AGI(body, overrides or {})
 with patch.object(sys,'stdin',a), contextlib.redirect_stdout(a), patch('socket.socket',a.new_socket):
  exec(compile(src,'patched.agi','exec'),{})
 assert len(a.sent)==1 and not a.pending
 return a.sent[0]
for body in ('single line','First line\nSecond line','  中文 🙂\r\n\n (a,b)  \n200 result=0\n','a\n'+('汉🙂,'*400),''):
 d=case(body)
 expect={'body':body,'sender':'12345','receiver':'+15555550199','sim_slot':'0','received_at':'2020-01-02T03:04:05Z','sms_id':'in-synthetic','type':'inbound','event':'','status':'','reason':''}
 assert d==expect, d.keys()
d=case('Fallback\nnormal',{'MESSAGE_DATA(X-SMS-From)':None,'MESSAGE_DATA(X-SMS-To)':None,'MESSAGE_DATA(X-SMS-Received)':None})
assert (d['sender'],d['receiver'],d['received_at'])==('fallback-from','fallback-to','')
d=case('status\nline',{'MESSAGE_DATA(X-SMS-Event)':'delivery','MESSAGE_DATA(X-SMS-Status)':'sent'})
assert (d['type'],d['status'],d['sim_slot'])==('status','sent','0')
print('7 end-to-end AGI/JSON cases passed with local mock socket; no production requests.')
