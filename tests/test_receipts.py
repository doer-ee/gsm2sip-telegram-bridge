from pathlib import Path
from tempfile import TemporaryDirectory
import io,json,time
with TemporaryDirectory() as d:
 src=(Path(__file__).resolve().parents[1] / 'src' / 'sms_telegram.py').read_text().replace('TOKEN, ALLOWED_CHAT, AMI_SECRET = load_config()', 'TOKEN, ALLOWED_CHAT, AMI_SECRET = "fake", "123", "fake"').replace('DB_PATH = "/var/lib/sms-telegram/state.sqlite3"', 'DB_PATH = '+repr(d+'/state.sqlite3'))
 g={'__name__':'test'}
 exec(compile(src,'patched.py','exec'),g)
 def packet(id,event='submitted',expected='200',header=True):
  item={'type':'status' if header else 'inbound','event':event if header else '', 'sms_id':id, 'body':json.dumps({'id':id,'event':event})}
  return ingest(item,expected)
 def ingest(item,want='200'):
  h=g['IncomingHandler'].__new__(g['IncomingHandler'])
  h.rfile=io.BytesIO(json.dumps(item).encode()+b'\n')
  h.wfile=io.BytesIO()
  h.handle()
  assert h.wfile.getvalue()==(want+'\n').encode()
 def inbound_count():
  return g['STORE'].db.execute('SELECT count(*) FROM inbound_delivery').fetchone()[0]
 def orig(out):
  return g['STORE'].db.execute('SELECT telegram_message_id FROM outbound WHERE sms_id=?',(out,)).fetchone()
 emotion=[]
 g['reply_target']=lambda m: ('12345','0')
 g['react_to_message']=lambda msg,emoji: emotion.append((msg,emoji))
 g['send_telegram']=lambda *args: (_ for _ in ()).throw(AssertionError('unexpected send'))
 calls=[]
 def ami(recipient,slot,body,id):
  assert orig(id)==(94,)
  packet(id,'failed')
  g['handle_status'](g['STORE'].next_receipt())
  calls.append(id)
 g['ami_message']=ami
 m={'chat':{'id':123}, 'from':{'id':123},'message_id':94,'text':'TEST ONLY'}
 g['handle_telegram_message'](m)
 g['handle_telegram_message'](m)
 packet('tg-123-94','submitted')
 assert len(calls)==1 and emotion==[(94,'👎')] and g['STORE'].next_receipt() is None and inbound_count()==0
 # An early unmatched status survives a bridge restart, then joins to the original.
 packet('tg-123-95',header=False)
 assert g['STORE'].next_receipt() is None and inbound_count()==0
 g['STORE'].db.close()
 g['STORE']=g['Store']()
 g['STORE'].outbound('tg-123-95',95,'12345','0','test')
 g['handle_status'](g['STORE'].next_receipt())
 assert emotion[-1]==(95,'👍')
 packet('tg-123-95','undelivered')
 g['handle_status'](g['STORE'].next_receipt())
 packet('tg-123-95','submitted')
 assert emotion[-1]==(95,'👎') and g['STORE'].next_receipt() is None
 # Same JSON sent in a true inbound message is not a receipt.
 ingest({'type':'inbound','body':json.dumps({'id':'tg-123-95','event':'submitted'}),'sms_id':'in-example','received_at':'2020-01-02T03:04:05Z','sim_slot':'0'})
 assert inbound_count()==1
 # Conflicting metadata is discarded rather than changing the original reaction.
 ingest({'type':'status','sms_id':'tg-123-95','event':'failed','body':json.dumps({'id':'tg-123-95','event':'submitted'})})
 assert inbound_count()==1 and g['STORE'].next_receipt() is None
 g['STORE'].outbound('tg-123-96',96,'12345','0','test')
 packet('tg-123-96','delivered')
 g['react_to_message']=lambda *args: (_ for _ in ()).throw(IOError('synthetic failure'))
 g['handle_status'](g['STORE'].next_receipt())
 assert g['STORE'].next_receipt() is None and g['STORE'].db.execute("SELECT applied,next_attempt>0 FROM outbound_receipt WHERE sms_id='tg-123-96'").fetchone()==(0,1)
 print('PASS: early failure, no duplicate dispatch, durable unmatched receipt, headerless recovery, terminal ordering, incoming JSON, conflicting report, reaction retry')
