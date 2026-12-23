"""Orbit — private, general-purpose desktop AI assistant with verified updates.
Python 3.9+; no third-party packages.
"""
import json
import re
from pathlib import Path
import tkinter as tk
from tkinter import messagebox, ttk
import os
import hashlib
import threading
import queue
import time
import urllib.error
import urllib.request

APP_VERSION = '1.4.0'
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


class Orbit:
    def __init__(self, root):
        self.root = root
        root.title('Orbit — Desktop Assistant')
        root.geometry('980x720')
        root.minsize(770, 560)
        self.settings = read_settings()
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
        self.tab_settings = ttk.Frame(tabs, padding=18)
        tabs.add(self.tab_ai, text='  Assistant  ')
        tabs.add(self.tab_settings, text='  Settings & Updates  ')
        self.setup_ai()
        self.setup_settings()
        if self.manifest.get().startswith('https://') and self.auto_updates.get():
            root.after(2500, lambda: self.check_update(silent=True))
        self.say('Orbit', 'Hello! I’m Orbit, your local desktop assistant. Ask me questions, brainstorm ideas, work through code, or plan a project. I’m ready when you are.')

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
                    'messages':[{'role':'system','content':'You are Orbit, a capable, friendly, practical general-purpose desktop assistant. Help with questions, writing, coding, planning, and troubleshooting. You run locally. Do not claim to control applications, browse the web, or access accounts unless these capabilities are actually available. Be candid about limitations.'}] + history}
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
