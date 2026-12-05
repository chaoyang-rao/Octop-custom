"""Execute the packaged plugin against an isolated in-memory Obsidian vault."""

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from octop.infra.knowledge.meeting_obsidian import PLUGIN_JS


def _verify_plugin(tmp_path: Path) -> None:
    plugin = tmp_path / "plugin.js"
    plugin.write_text(PLUGIN_JS, encoding="utf-8")
    harness = tmp_path / "harness.cjs"
    harness.write_text(
        r"""
const vm=require('node:vm'), fs=require('node:fs'), assert=require('node:assert/strict');
const {webcrypto,createHash}=require('node:crypto');
const files=new Map(), folders=new Set(), notices=[], requests=[];
let remote='original minutes', hostile=false;
const sha=text=>createHash('sha256').update(text).digest('hex');
const requestUrl=async options=>{
 requests.push(options);
 if(options.url.endsWith('/manifest')) return {json:{vault_id:'dept-kb',files:[{id:'doc-1',path:hostile?'../escape.md':'minutes.md',sha256:sha(remote)}]}};
 return {text:remote};
};
class Plugin {
 async loadData(){return {server:'https://company.example',token:'fixture-only',hashes:{}};}
 async saveData(value){this.saved=value;}
 addSettingTab(tab){this.settingTab=tab;}
 addCommand(){}
 registerInterval(){}
}
class Notice {constructor(value){notices.push(value);}}
class PluginSettingTab {constructor(app){this.app=app;this.containerEl={empty(){},createEl(){}};}}
class Setting {
 setName(){return this;}setDesc(){return this;}
 addText(callback){callback({inputEl:{},setValue(value){assert.notEqual(value,undefined);return this;},onChange(){return this;}});return this;}
 addButton(callback){callback({setButtonText(){return this;},onClick(){return this;}});return this;}
}
const sandbox={module:{exports:{}},console,crypto:webcrypto,TextEncoder,URL,
 window:{setInterval(){return 1;}},
 require:()=>({Plugin,PluginSettingTab,Setting,Notice,requestUrl})};
vm.runInNewContext(fs.readFileSync(process.argv[2],'utf8'),sandbox);
const plugin=new sandbox.module.exports();
plugin.settings={server:'https://company.example',token:'fixture-only',hashes:{}};
plugin.app={vault:{
 getAbstractFileByPath:path=>files.has(path)?{path}:folders.has(path)?{path,folder:true}:null,
 read:async file=>files.get(file.path),
 createFolder:async path=>folders.add(path),
 create:async(path,text)=>{assert(!files.has(path));files.set(path,text);},
 modify:async(file,text)=>files.set(file.path,text),
}};
(async()=>{
 await plugin.onload();plugin.settingTab.display();
 await plugin.sync(false);
 const target='Octop会议/dept-kb/minutes.md';
 assert.equal(files.get(target),'original minutes');
 files.set(target,'my personal correction');remote='updated server minutes';
 await plugin.sync(false);
 assert.equal(files.get(target),'my personal correction');
 assert.equal(files.get(target.replace('.md','.server-'+sha(remote).slice(0,12)+'.md')),remote);
 assert.equal(notices.length,1);
 const count=files.size;await plugin.sync(false);
 assert.equal(files.size,count);assert.equal(notices.length,1);
 hostile=true;await plugin.sync(false);
 assert.equal(files.size,count);
 assert(requests.every(r=>!r.method||r.method==='GET'));
 assert(requests.every(r=>r.url.startsWith('https://company.example/integrations/obsidian/')));
 console.log('plugin pull, local conflict retention, repeat sync and traversal rejection passed');
})().catch(error=>{console.error(error);process.exitCode=1;});
""",
        encoding="utf-8",
    )
    result = subprocess.run(
        [shutil.which("node"), str(harness), str(plugin)],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr


@unittest.skipUnless(shutil.which("node"), "Node is required to execute an Obsidian plugin")
class MeetingObsidianPluginTests(unittest.TestCase):
    def test_pull_preserves_local_edits_and_does_not_repeat_conflict_notifications(self):
        with tempfile.TemporaryDirectory() as directory:
            _verify_plugin(Path(directory))
