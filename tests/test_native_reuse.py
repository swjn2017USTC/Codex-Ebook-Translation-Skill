import unittest, tempfile, copy
from pathlib import Path
from unittest.mock import patch
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "codex-ebook-translation-skill" / "scripts"))

from desktop import DesktopQueue
from runtime import read,write,file_digest,JobError
from term_index import build

class Native(unittest.TestCase):
    def setUp(self):
        d=tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.p=Path(d.name)
        for prop in ['identity','guard']:
            m=patch('efficiency.'+prop,return_value=3)
            m.start()
            self.addCleanup(m.stop)
        src=self.p/'edition'
        src.write_text('edition')
        self.m=dict(edition=dict(path=str(src),sha256=file_digest(src)),native_root='mock',policy='1',
          chapters=[dict(id='ch',terms=[dict(id='t',term='Name',chinese='名字')],term_dependencies_verified=True,
          approval=dict(source=True,notes=True,terminology=True),
          units=[dict(id=i,text='Name' if i=='a' else 'text',term_ids=['t'] if i=='a' else [],section='one') for i in 'abc'])])
        self.q=DesktopQueue(self.p/'original')
        self.q.initialize(self.m)
        self.m['reuse_from']=str(self.q.state)
    def complete(self,role,body):
        c=self.q.claim(role,role,role)
        path=self.p/role
        write(path,body)
        receipt={k:c[k] for k in ('job','worker','thread','lease','input_sha256')}
        receipt.update({k:v for k,v in c['input'].items() if k in ('source_sha256','candidate_sha256')})
        self.q.submit(dict(receipt,outcome='complete',artifact={'path':str(path),'sha256':file_digest(path)}))
    def approve(self):
        self.complete('translator',dict(units=[dict(id=i,zh='中文译文') for i in 'abc']))
        self.complete('reviewer',dict(issues=[],passed_ids=list('abc')))
    def count(self,folder,manifest):
        other=DesktopQueue(self.p/folder)
        other.initialize(manifest)
        return other.compact()['accepted_units']
    def test_terms_and_context(self):
        self.approve()
        self.assertEqual(self.count('copy',self.m),3)
        m=copy.deepcopy(self.m)
        m['chapters'][0]['terms'][0]['chinese']='新译'
        self.assertEqual(self.count('term',m),2)
        m['chapters'][0]['units'][0]['text']='changed'
        self.assertEqual(self.count('text',m),1)
        self.assertEqual(self.count('policy',dict(self.m,policy='2')),0)
    def test_proof_drift(self):
        self.approve()
        proof=self.q.accepted()['accepted'][0]
        Path(proof['review_receipt']['path']).write_text('{}')
        self.assertEqual(self.count('stale',self.m),0)
    def test_route_and_cap(self):
        with patch('efficiency.identity',side_effect=ValueError):
            with self.assertRaises(ValueError):self.q.claim('translator','a','a')
        with patch('efficiency.guard',return_value=0):
            self.assertEqual(self.q.claim('translator','a','a')['reason'],'budget_or_meter_pause')
    def test_terms(self):
        r=build([dict(id=i,text='《日本史》 王氏') for i in 'ab'],[])
        self.assertEqual(r['日本史']['ids'],['a','b'])

if __name__=='__main__':unittest.main()
