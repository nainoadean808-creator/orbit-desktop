"""Orbit desktop assistant — TikTok analysis + private local AI assistant + opt-in verified updater.
Python 3.9+; no third-party packages. Does not log into TikTok.
"""
import csv
import io
import json
import re
import zipfile
from pathlib import Path
from urllib.parse import urlparse, unquote
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
import os
import hashlib
import threading
import queue
import time
import urllib.error
import urllib.request
import webbrowser

APP_VERSION = '1.3.0'
SETTINGS_FILE = Path.home() / '.orbit_desktop_settings.json'
DEFAULT_MODEL = 'qwen3:4b'

def read_settings():
    try:
        settings = json.loads(SETTINGS_FILE.read_text(encoding='utf-8'))
        return settings if isinstance(settings, dict) else {}
    except (OSError, ValueError):
        return {}

def save_settings(data):
    SETTINGS_FILE.write_text(json.dumps(data, indent=2), encoding='utf-8')

USERNAME = re.compile(r'^[A-Za-z0-9._]{2,30}$')
URL = re.compile(r'(?:https?://)?(?:www\.)?tiktok\.com/@([A-Za-z0-9._]+)', re.I)
LABEL = re.compile(r'^(?:username|user name|uniqueid|unique id|user):\s*@?([A-Za-z0-9._]+)\s*$', re.I)


def normalize(value):
    if not isinstance(value, str):
        return None
    value = value.strip().strip('"\'')
    match = URL.search(value)
    if match:
        value = match.group(1)
    else:
        value = value.lstrip('@').strip()
    value = value.rstrip('/')
    if USERNAME.fullmatch(value) and not value.isdigit():
        return value.lower()
    return None


def flatten_people(obj):
    """Only take strings that are explicitly usernames or TikTok URLs."""
    found = set()
    if isinstance(obj, list):
        for item in obj:
            found.update(flatten_people(item))
    elif isinstance(obj, dict):
        for key, value in obj.items():
            k = re.sub(r'[^a-z0-9]', '', key.lower())
            if k in ('username', 'uniqueid', 'userhandle', 'handle', 'userlink', 'profilelink', 'link', 'url') and isinstance(value, str):
                user = normalize(value) if k not in ('url', 'link', 'userlink', 'profilelink') else (URL.search(value).group(1).lower() if URL.search(value) else None)
                if user: found.add(user)
            elif isinstance(value, (dict, list)):
                found.update(flatten_people(value))
    elif isinstance(obj, str):
        match = URL.search(obj)
        if match: found.add(match.group(1).lower())
    return found


def section_type(name):
    name = re.sub(r'[^a-z0-9]', '', name.lower())
    if 'following' in name or name in ('followinglist',): return 'following'
    if 'follower' in name or 'fanslist' in name or name == 'fans': return 'followers'
    return None


def extract_json(data):
    result = {'followers': set(), 'following': set()}
    detected = set()
    def walk(node):
        if isinstance(node, dict):
            for key, value in node.items():
                kind = section_type(key)
                if kind and isinstance(value, (list, dict)):
                    detected.add(kind)
                    result[kind].update(flatten_people(value))
                if isinstance(value, (dict, list)):
                    walk(value)
        elif isinstance(node, list):
            for child in node: walk(child)
    walk(data)
    return result, detected


def extract_txt(contents):
    found = set()
    for line in contents.splitlines():
        line = line.strip()
        m = URL.search(line) or LABEL.match(line)
        if m:
            found.add(m.group(1).lower())
        elif line.startswith('@'):
            user = normalize(line)
            if user: found.add(user)
        elif USERNAME.fullmatch(line) and not line.isdigit() and ' ' not in line:
            # Standalone usernames are common in TikTok TXT exports.
            if line.lower() not in ('username', 'date', 'link', 'profile', 'following', 'follower'):
                found.add(line.lower())
    return found


def load_export(path):
    path = Path(path)
    collected = {'followers': set(), 'following': set()}
    detected = set()
    if path.suffix.lower() == '.zip':
        with zipfile.ZipFile(path) as z:
            items = []
            for info in z.infolist():
                name = info.filename
                if info.is_dir() or info.file_size > 80_000_000: continue
                if Path(name).suffix.lower() not in ('.txt', '.json'): continue
                items.append((name, z.read(info)))
    elif path.suffix.lower() in ('.txt', '.json'):
        items = [(path.name, path.read_bytes())]
    else:
        raise ValueError('Choose a TikTok ZIP, JSON, or TXT file.')
    for name, raw in items:
        ext = Path(name).suffix.lower()
        if ext == '.json':
            try: obj = json.loads(raw.decode('utf-8-sig'))
            except (ValueError, UnicodeError): continue
            result, kinds = extract_json(obj)
            detected.update(kinds)
            for kind in collected: collected[kind].update(result[kind])
        else:
            kind = section_type(Path(name).stem)
            if kind:
                detected.add(kind)
                for encoding in ('utf-8-sig', 'utf-16', 'latin-1'):
                    try:
                        text = raw.decode(encoding)
                        break
                    except UnicodeError: continue
                collected[kind].update(extract_txt(text))
    return collected, detected


class Orbit:
    def __init__(self, root):
        self.root = root
        root.title('Orbit — Desktop Assistant')
        root.geometry('980x720')
        root.minsize(770, 560)
        self.settings = read_settings()
        self.data = {}
        self.current = []
        self.group = tk.StringVar(value='Not following me back')
        self.query = tk.StringVar()
        self.status = tk.StringVar(value='Import a TikTok ZIP export. Your data stays on this PC.')
        self.chat_history = []
        self.events = queue.Queue()
        self.busy = False
        self.active_answer = ''
        self.pending_message = None
        self.busy_started = 0
        self.root.after(80, self.poll_events)
        self.model = tk.StringVar(value=self.settings.get('model', DEFAULT_MODEL))
        self.manifest = tk.StringVar(value=self.settings.get('update_manifest', ''))
        self.auto_updates = tk.BooleanVar(value=self.settings.get('auto_check_updates', True))

        style = ttk.Style()
        try: style.theme_use('clam')
        except tk.TclError: pass
        style.configure('Title.TLabel', font=('Segoe UI', 23, 'bold'))
        style.configure('Subtitle.TLabel', font=('Segoe UI', 10))
        style.configure('TButton', padding=8)

        header = ttk.Frame(root, padding=(22, 17, 22, 8)); header.pack(fill='x')
        ttk.Label(header, text='◉  Orbit', style='Title.TLabel').pack(side='left')
        ttk.Label(header, text='YOUR DESKTOP ASSISTANT  •  v' + APP_VERSION, style='Subtitle.TLabel').pack(side='right')
        tabs = ttk.Notebook(root); tabs.pack(fill='both', expand=True, padx=20, pady=(0, 20))
        self.tab_ai = ttk.Frame(tabs, padding=18)
        self.tab_social = ttk.Frame(tabs, padding=18)
        self.tab_settings = ttk.Frame(tabs, padding=18)
        tabs.add(self.tab_ai, text='  Assistant  ')
        tabs.add(self.tab_social, text='  Social Insights  ')
        tabs.add(self.tab_settings, text='  Settings & Updates  ')
        self.setup_ai()
        self.setup_social()
        self.setup_settings()
        if self.manifest.get().startswith('https://') and self.auto_updates.get():
            root.after(2500, lambda: self.check_update(silent=True))
        self.say('Orbit', 'Hi! I can help with your TikTok export and chat through a private AI model running on your computer. For AI chat, install Ollama, run: ollama pull llama3.2, then start chatting. No account key needed.')

    def setup_ai(self):
        # Reserve space for the input before the expanding chat transcript.
        # This keeps typing controls visible on smaller screens / high DPI.
        bar = ttk.Frame(self.tab_ai)
        bar.pack(side='bottom', fill='x', pady=(8, 0))
        self.prompt = ttk.Entry(bar, font=('Segoe UI', 11))
        self.prompt.pack(side='left', fill='x', expand=True)
        self.prompt.bind('<Return>', lambda _: self.send())
        self.send_btn = ttk.Button(bar, text='Send', command=self.send)
        self.send_btn.pack(side='left', padx=(10, 0))
        self.ai_status = tk.StringVar(value='Ready')
        ttk.Label(self.tab_ai, textvariable=self.ai_status, foreground='#196d93').pack(side='bottom', anchor='w', pady=(5, 0))
        ttk.Button(self.tab_ai, text='Try: summarize my TikTok results',
                   command=lambda: self.preset('summarize my TikTok results')).pack(
                       side='bottom', anchor='w', pady=(6, 0))
        ttk.Label(self.tab_ai, text='Ask Orbit', font=('Segoe UI', 17, 'bold')).pack(
            side='top', anchor='w')
        ttk.Label(self.tab_ai,
                  text='Private AI chat runs on your PC with Ollama. No subscription or account key needed.',
                  wraplength=780).pack(side='top', anchor='w', pady=(3, 8))
        self.chat = tk.Text(self.tab_ai, state='disabled', wrap='word',
                            font=('Segoe UI', 11), padx=13, pady=12, height=8)
        self.chat.pack(side='top', fill='both', expand=True)

    def preset(self, msg):
        self.prompt.delete(0,'end'); self.prompt.insert(0,msg); self.send()

    def say(self, who, msg):
        self.chat.configure(state='normal')
        self.chat.insert('end', f'{who}: {msg}\n\n')
        self.chat.see('end'); self.chat.configure(state='disabled')

    def poll_events(self):
        try:
            while True:
                event, value = self.events.get_nowait()
                if event == 'chunk':
                    self.active_answer += value
                    self.chat.configure(state='normal')
                    self.chat.insert('end', value)
                    self.chat.see('end')
                    self.chat.configure(state='disabled')
                elif event == 'error':
                    if self.active_answer:
                        self.say('Orbit', 'Response stopped: ' + value)
                    else:
                        self.chat.configure(state='normal')
                        self.chat.insert('end', 'ERROR: ' + value + '\n\n')
                        self.chat.configure(state='disabled')
                    self.end_request(False)
                elif event == 'done':
                    self.end_request(True)
        except queue.Empty:
            pass
        if self.busy:
            dots = '.' * (1 + int((time.monotonic()-self.busy_started)*2)%3)
            elapsed = int(time.monotonic()-self.busy_started)
            self.ai_status.set(f'Orbit is thinking{dots}  ({elapsed}s)')
        self.root.after(100, self.poll_events)

    def end_request(self, success):
        if success and self.active_answer.strip():
            self.chat_history.extend([{'role':'user','content':self.pending_message},
                                      {'role':'assistant','content':self.active_answer}])
            self.chat_history = self.chat_history[-20:]
        self.chat.configure(state='normal')
        self.chat.insert('end', '\n\n')
        self.chat.see('end')
        self.chat.configure(state='disabled')
        self.busy = False
        self.pending_message = None
        self.send_btn.configure(state='normal')
        self.ai_status.set('Ready' if success else 'Could not connect — see error above')
        self.prompt.focus_set()

    def send(self):
        if self.busy:
            return
        msg = self.prompt.get().strip()
        if not msg:
            return
        self.prompt.delete(0, 'end')
        self.say('You', msg)
        low = msg.lower()
        if ('tiktok' in low or 'follower' in low or 'follow back' in low) and ('summary' in low or 'summar' in low or 'result' in low or 'who' in low):
            if not self.data:
                self.say('Orbit', 'Import your TikTok export under Social Insights first.')
            else:
                a = self.data['followers']; b = self.data['following']
                examples = ', '.join('@'+u for u in sorted(b-a)[:12]) or 'none'
                self.say('Orbit', f'You have {len(a):,} followers and follow {len(b):,} accounts. {len(b-a):,} do not follow you back; {len(a-b):,} follow you without a follow-back; {len(a&b):,} are mutuals. First 12 non-followbacks: {examples}. This is a snapshot of your export.')
            return
        if any(t in low for t in ('import tiktok', 'how do i import', 'load export')):
            self.say('Orbit', 'In Social Insights, click Import TikTok Export, then choose the ZIP you downloaded from TikTok.')
            return
        if any(t in low for t in ('update app', 'how to update', 'updates')):
            self.say('Orbit', 'Open Settings & Updates. You need a published HTTPS update-manifest before the update button will work.')
            return
        self.busy = True
        self.busy_started = time.monotonic()
        self.active_answer = ''
        self.pending_message = msg
        self.send_btn.configure(state='disabled')
        model = self.model.get().strip() or DEFAULT_MODEL
        history = self.chat_history[-16:] + [{'role':'user', 'content':msg}]
        self.chat.configure(state='normal')
        self.chat.insert('end', 'Orbit: ')
        self.chat.configure(state='disabled')
        def worker():
            try:
                # Streaming gives visible text as it is generated rather than waiting for full completion.
                payload = {'model':model, 'stream':True,
                    'messages':[{'role':'system','content':'You are Orbit, a friendly and practical Windows desktop assistant. Do not claim to control apps or access accounts. TikTok data is only available after users import an export.'}] + history}
                req = urllib.request.Request('http://127.0.0.1:11434/api/chat',
                    data=json.dumps(payload).encode('utf-8'),
                    headers={'Content-Type':'application/json'}, method='POST')
                with urllib.request.urlopen(req, timeout=180) as resp:
                    for line in resp:
                        if not line.strip():
                            continue
                        obj=json.loads(line)
                        if obj.get('error'):
                            raise RuntimeError(obj['error'])
                        part=obj.get('message',{}).get('content','')
                        if part:
                            self.events.put(('chunk',part))
                        if obj.get('done'):
                            break
                self.events.put(('done',None))
            except urllib.error.HTTPError as exc:
                details=exc.read().decode('utf-8','replace')[:500]
                self.events.put(('error',f'Ollama returned HTTP {exc.code}: {details}. Check whether model {model!r} is installed with: ollama list'))
            except (urllib.error.URLError, ConnectionError, TimeoutError) as exc:
                self.events.put(('error',f'Cannot reach Ollama at 127.0.0.1:11434 ({exc}). Open Ollama from Start menu, then run: ollama list'))
            except Exception as exc:
                self.events.put(('error',f'{type(exc).__name__}: {exc}. Check Command Prompt with: ollama list'))
        threading.Thread(target=worker,daemon=True).start()

    def setup_social(self):
        ttk.Label(self.tab_social, text='Social Insights', font=('Segoe UI',17,'bold')).pack(anchor='w')
        ttk.Label(self.tab_social, text='See who does not follow you back. No TikTok password or scraping.').pack(anchor='w',pady=(3,10))
        ttk.Button(self.tab_social,text='Import TikTok Export (ZIP / JSON / TXT)',command=self.import_export).pack(anchor='w')
        ttk.Label(self.tab_social,textvariable=self.status,wraplength=810).pack(anchor='w',pady=(12,12))
        bar=ttk.Frame(self.tab_social); bar.pack(fill='x')
        for name in ('Not following me back','I don’t follow back','Mutual follows'):
            ttk.Radiobutton(bar,text=name,variable=self.group,value=name,command=self.refresh).pack(side='left',padx=(0,14))
        row=ttk.Frame(self.tab_social);row.pack(fill='x',pady=(12,8))
        ttk.Label(row,text='Find username').pack(side='left')
        ttk.Entry(row,textvariable=self.query).pack(side='left',fill='x',expand=True,padx=10)
        self.query.trace_add('write',lambda *_:self.refresh())
        self.tree=ttk.Treeview(self.tab_social,columns=('user','link'),show='headings')
        self.tree.heading('user',text='Username');self.tree.heading('link',text='Profile link')
        self.tree.column('user',width=240);self.tree.column('link',width=490)
        self.tree.pack(fill='both',expand=True)
        self.tree.bind('<Double-1>',self.open_profile)
        buttons=ttk.Frame(self.tab_social);buttons.pack(fill='x',pady=(12,0))
        ttk.Button(buttons,text='Save CSV',command=self.csv_export).pack(side='left')
        ttk.Button(buttons,text='Copy usernames',command=self.copy).pack(side='left',padx=10)
        ttk.Label(buttons,text='Double-click a row to open its profile.').pack(side='right')

    def import_export(self):
        p=filedialog.askopenfilename(filetypes=[('TikTok export','*.zip *.json *.txt'),('All files','*.*')])
        if not p:return
        try:
            lists,detected=load_export(p)
            if detected != {'followers','following'} or not all(lists.values()):
                raise ValueError('Could not read both follower and following lists. Try the full TikTok JSON ZIP export.')
            self.data=lists
            a=lists['followers'];b=lists['following']
            self.status.set(f'{len(a):,} followers • {len(b):,} following • {len(b-a):,} not following back • {len(a&b):,} mutuals. Export snapshot, not live data.')
            self.refresh()
        except Exception as e:messagebox.showerror('Import failed',str(e))

    def refresh(self):
        for item in self.tree.get_children():self.tree.delete(item)
        if not self.data:self.current=[];return
        a=self.data['followers'];b=self.data['following']
        candidates={'Not following me back':b-a,'I don’t follow back':a-b,'Mutual follows':a&b}[self.group.get()]
        q=self.query.get().lower().strip().lstrip('@')
        self.current=sorted(u for u in candidates if q in u)
        for u in self.current:self.tree.insert('', 'end',values=('@'+u,'https://www.tiktok.com/@'+u))

    def open_profile(self,_):
        sel=self.tree.selection()
        if sel:webbrowser.open(self.tree.item(sel[0])['values'][1])

    def csv_export(self):
        if not self.data:messagebox.showinfo('Import needed','Import your data first.');return
        p=filedialog.asksaveasfilename(defaultextension='.csv',filetypes=[('CSV','*.csv')])
        if p:
            with open(p,'w',newline='',encoding='utf-8-sig') as fh:
                w=csv.writer(fh);w.writerow(['username','profile_url'])
                w.writerows(('@'+u,'https://www.tiktok.com/@'+u) for u in self.current)
            messagebox.showinfo('Saved','CSV exported.')

    def copy(self):
        self.root.clipboard_clear();self.root.clipboard_append('\n'.join('@'+u for u in self.current))
        messagebox.showinfo('Copied',f'Copied {len(self.current)} usernames.')

    def setup_settings(self):
        ttk.Label(self.tab_settings,text='Settings & Updates',font=('Segoe UI',17,'bold')).pack(anchor='w')
        ttk.Label(self.tab_settings,text='Private AI chat (runs on your PC)',font=('Segoe UI',12,'bold')).pack(anchor='w',pady=(18,6))
        ttk.Label(self.tab_settings,text='Install Ollama, then in Command Prompt run: ollama pull qwen3:4b',wraplength=800).pack(anchor='w',pady=(0,8))
        ttk.Label(self.tab_settings,text='Local model name:').pack(anchor='w')
        ttk.Entry(self.tab_settings,textvariable=self.model,width=45).pack(anchor='w',pady=(5,9))
        ttk.Label(self.tab_settings,text='Chats are sent only to the AI service on this PC (127.0.0.1). The model must be downloaded once; processing speed depends on your PC.',wraplength=800).pack(anchor='w')
        ttk.Separator(self.tab_settings,orient='horizontal').pack(fill='x',pady=20)
        ttk.Label(self.tab_settings,text='Install updates inside Orbit',font=('Segoe UI',12,'bold')).pack(anchor='w',pady=(0,6))
        ttk.Label(self.tab_settings,text='Update manifest URL (HTTPS):').pack(anchor='w')
        ttk.Entry(self.tab_settings,textvariable=self.manifest).pack(fill='x',pady=(5,9))
        ttk.Label(self.tab_settings,text='Requires a trusted published manifest with version, url, and sha256. A source is not yet configured.',wraplength=800).pack(anchor='w',pady=(0,8))
        ttk.Checkbutton(self.tab_settings,text='Automatically check for updates when Orbit starts',variable=self.auto_updates).pack(anchor='w',pady=(0,8))
        ttk.Label(self.tab_settings,text='New versions are downloaded and installed after you approve. Restart Orbit to use the new version.',wraplength=800).pack(anchor='w',pady=(0,8))
        ttk.Button(self.tab_settings,text='Save settings',command=self.store_settings).pack(anchor='w')
        ttk.Button(self.tab_settings,text='Check for Update',command=self.check_update).pack(anchor='w',pady=(10,5))
        self.update_status=tk.StringVar(value='No update source configured.' if not self.manifest.get() else 'Ready to check for updates.')
        ttk.Label(self.tab_settings,textvariable=self.update_status,wraplength=800).pack(anchor='w',pady=6)

    def store_settings(self):
        save_settings({'model':self.model.get().strip(),'update_manifest':self.manifest.get().strip(),'auto_check_updates':self.auto_updates.get()})
        messagebox.showinfo('Saved','Local model and update URL saved.')

    def check_update(self, silent=False):
        url=self.manifest.get().strip()
        if not url.startswith('https://'):
            if not silent: messagebox.showerror('HTTPS required','Enter the HTTPS URL of your update manifest.')
            return
        self.update_status.set('Checking for update…')
        def worker():
            try:
                with urllib.request.urlopen(url,timeout=15) as f:
                    manifest=json.loads(f.read(100_000))
                version=str(manifest['version']); source=str(manifest['url']); digest=str(manifest['sha256']).lower()
                if not re.fullmatch('[a-f0-9]{64}',digest) or not source.startswith('https://'):
                    raise ValueError('Manifest requires valid HTTPS url and SHA-256.')
                # Don't offer older releases or re-install current version.
                if not re.fullmatch(r'\d+\.\d+\.\d+', version):
                    raise ValueError('Invalid semantic version in manifest.')
                if tuple(map(int, version.split('.'))) <= tuple(map(int, APP_VERSION.split('.'))):
                    self.root.after(0,lambda:self.update_status.set('You already have version '+APP_VERSION+'.'));return
                self.root.after(0,lambda:self.offer_update(version,source,digest))
            except Exception as e:
                self.root.after(0,lambda:self.update_status.set('Update check failed: '+str(e)))
        threading.Thread(target=worker,daemon=True).start()

    def offer_update(self,version,source,digest):
        self.update_status.set(f'Available: {version}; installed: {APP_VERSION}')
        if not messagebox.askyesno('Install update?',f'Download and install Orbit version {version}?\n\nSource: {source}\n\nA SHA-256 hash will be verified. The app needs restarting afterward. Only use an update URL you trust.'):
            return
        self.update_status.set('Downloading and verifying…')
        def worker():
            try:
                # Only update the local source file, never execute downloaded data immediately.
                with urllib.request.urlopen(source,timeout=25) as f: blob=f.read(2_000_001)
                if len(blob)>2_000_000:raise ValueError('Update too large.')
                if hashlib.sha256(blob).hexdigest()!=digest:raise ValueError('SHA-256 mismatch. Update rejected.')
                compile(blob, '<orbit-update>', 'exec')
                target=Path(__file__).resolve()
                backup=target.with_suffix(target.suffix+'.bak')
                temp=target.with_suffix(target.suffix+'.new')
                temp.write_bytes(blob)
                if target.exists(): backup.write_bytes(target.read_bytes())
                os.replace(temp,target)
                result='Updated to '+version+'. Close Orbit and reopen it. Backup: '+backup.name
            except Exception as e:result='Update failed: '+str(e)
            self.root.after(0,lambda:self.update_status.set(result))
        threading.Thread(target=worker,daemon=True).start()

if __name__ == '__main__':
    root=tk.Tk();Orbit(root);root.mainloop()
