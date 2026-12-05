"""Small auditable Obsidian reader; its package contains no credentials."""

from __future__ import annotations

import io
import json
import zipfile

PLUGIN_JS = r"""const {Plugin, PluginSettingTab, Setting, Notice, requestUrl} = require('obsidian');
const defaults = {server:'', token:'', hashes:{}};
const hash = async text => Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text)))).map(x=>x.toString(16).padStart(2,'0')).join('');
const safe = path => path && !path.includes('\\') && !path.includes(':') && path.split('/').every(p=>p && p!=='.' && p!=='..' && !p.startsWith('.'));
module.exports = class MeetingVault extends Plugin {
  async onload() {
    this.settings = Object.assign({}, defaults, await this.loadData());
    this.addSettingTab(new Settings(this.app, this));
    this.addCommand({id:'sync-meetings', name:'同步部门会议知识', callback:()=>this.sync(true)});
    this.registerInterval(window.setInterval(()=>this.sync(false), 60000));
  }
  async api(path) {
    const base = this.settings.server.replace(/\/+$/,'');
    const parsed = new URL(base);
    if(parsed.protocol!=='https:' || parsed.username || parsed.password || parsed.search || parsed.hash || (parsed.pathname && parsed.pathname!=='/')) throw Error('请填写企业授权中心 HTTPS 地址');
    return requestUrl({url:base+'/integrations/obsidian'+path, headers:{Authorization:'Bearer '+this.settings.token}});
  }
  async folder(path) {
    let current='';
    for(const part of path.split('/')) {
      current = current ? current+'/'+part : part;
      if(!this.app.vault.getAbstractFileByPath(current)) await this.app.vault.createFolder(current);
    }
  }
  async sync(notify) {
    if(this.syncing || !this.settings.server || !this.settings.token) return;
    this.syncing=true;
    let count=0, conflicts=0;
    try {
      const manifest=(await this.api('/manifest')).json;
      if(!safe(manifest.vault_id)) throw Error('无效知识库标识');
      const root='Octop会议/'+manifest.vault_id;
      for(const entry of manifest.files) {
        if(!safe(entry.path) || !entry.path.endsWith('.md')) continue;
        const target=root+'/'+entry.path;
        const file=this.app.vault.getAbstractFileByPath(target);
        const previous=this.settings.hashes[target];
        const current=file ? await hash(await this.app.vault.read(file)) : null;
        if(current===entry.sha256) { this.settings.hashes[target]=entry.sha256; continue; }
        const text=(await this.api('/documents/'+encodeURIComponent(entry.id))).text;
        if(await hash(text)!==entry.sha256) throw Error('文档版本已变化，请稍后重新同步');
        await this.folder(target.slice(0,target.lastIndexOf('/')));
        if(file && current!==previous) {
          const incoming=target.replace(/\.md$/,'.server-'+entry.sha256.slice(0,12)+'.md');
          if(!this.app.vault.getAbstractFileByPath(incoming)) { await this.app.vault.create(incoming,text); conflicts++; }
          continue;
        }
        if(file) await this.app.vault.modify(file,text); else await this.app.vault.create(target,text);
        this.settings.hashes[target]=entry.sha256; count++;
      }
      await this.saveData(this.settings);
      if(notify || conflicts) new Notice('Octop会议：同步 '+count+' 篇；本地修改冲突 '+conflicts+' 篇（已保留并另存服务器版本）。');
    } catch(error) {
      if(notify) new Notice('Octop会议同步失败：'+error.message+'。请核对成员权限及30天只读授权。');
    } finally { this.syncing=false; }
  }
};
class Settings extends PluginSettingTab {
  constructor(app,plugin) { super(app,plugin); this.plugin=plugin; }
  display() {
    const c=this.containerEl; c.empty();
    c.createEl('h2',{text:'Octop 部门会议知识库'});
    c.createEl('p',{text:'服务器保存原始转录和纪要；每分钟拉取更新。本地修改保留，冲突版本另存；不会上传本地笔记或删除本地文件。'});
    new Setting(c).setName('企业授权中心 HTTPS 地址').addText(t=>t.setValue(this.plugin.settings.server).onChange(async v=>{this.plugin.settings.server=v.trim();await this.plugin.saveData(this.plugin.settings);}));
    new Setting(c).setName('本人只读授权').setDesc('在 Octop 的知识库页面创建，30天到期，可撤销。不要填写模型 API Key。').addText(t=>{t.inputEl.type='password';t.setValue(this.plugin.settings.token).onChange(async v=>{this.plugin.settings.token=v.trim();await this.plugin.saveData(this.plugin.settings);});});
    new Setting(c).setName('立即同步').addButton(b=>b.setButtonText('同步').onClick(()=>this.plugin.sync(true)));
  }
}
"""


def plugin_archive() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "octop-meeting-vault/manifest.json",
            json.dumps(
                {
                    "id": "octop-meeting-vault",
                    "name": "Octop 部门会议知识库",
                    "version": "0.1.0",
                    "minAppVersion": "1.5.0",
                    "description": "同步授权部门的服务器会议纪要，保留本地修改。",
                    "author": "Octop Custom",
                    "isDesktopOnly": False,
                },
                ensure_ascii=False,
            ),
        )
        archive.writestr("octop-meeting-vault/main.js", PLUGIN_JS)
        archive.writestr(
            "octop-meeting-vault/README.md",
            "将此目录放到 Obsidian Vault 的 .obsidian/plugins/，在社区插件中启用。\n在 Octop 知识库页面创建本人只读授权，填入插件设置；授权中心地址使用企业服务器 HTTPS 地址。\n仅同步到 Octop会议/ 子目录，不上传个人笔记、不删除文件；本地修改冲突时另存服务器版本。\n",
        )
    return buffer.getvalue()
