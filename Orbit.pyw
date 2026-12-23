"""Orbit desktop assistant — minimal local-first UI. Python 3.9+ (stdlib only)."""
import hashlib
import json
import os
import queue
import sqlite3
import uuid
from datetime import datetime
import re
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
import tkinter as tk
from tkinter import messagebox, simpledialog

APP_VERSION = '1.5.3'
DEFAULT_MODEL = 'qwen3:4b'
DEFAULT_MANIFEST = 'https://raw.githubusercontent.com/nainoadean808-creator/orbit-desktop/main/update.json'
SETTINGS_FILE = Path.home() / '.orbit_desktop_settings.json'
DATA_DIR = Path.home() / '.orbit_desktop'
DB_FILE = DATA_DIR / 'conversations.db'

# Calm, practical interface. No gradients, exaggerated glow, or decorative effects.
BG = '#111315'
SIDE = '#17191b'
PANEL = '#1b1e20'
INPUT = '#24282b'
BORDER = '#34383a'
TEXT = '#ecedeb'
MUTED = '#9ca3a3'
FAINT = '#747c7c'
ACCENT = '#a8c6bd'
DANGER = '#e2a7a3'
FONT = 'Segoe UI'


def read_settings():
    try:
        data = json.loads(SETTINGS_FILE.read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_settings(settings):
    SETTINGS_FILE.write_text(json.dumps(settings, indent=2), encoding='utf-8')


def label(parent, text='', size=10, color=TEXT, weight='normal', **kw):
    return tk.Label(parent, text=text, bg=parent.cget('bg'), fg=color,
                    font=(FONT, size, weight), **kw)


class ConversationStore:
    """Local SQLite store; never sends conversation history to GitHub."""
    def __init__(self, path=DB_FILE):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute('CREATE TABLE IF NOT EXISTS conversations ('
                       'id TEXT PRIMARY KEY, title TEXT NOT NULL, '
                       'created_at TEXT NOT NULL, updated_at TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS messages ('
                       'id INTEGER PRIMARY KEY AUTOINCREMENT, conversation_id TEXT NOT NULL, '
                       'speaker TEXT NOT NULL, content TEXT NOT NULL, '
                       'created_at TEXT NOT NULL, '
                       'FOREIGN KEY(conversation_id) REFERENCES conversations(id) ON DELETE CASCADE)')
            db.execute('CREATE INDEX IF NOT EXISTS messages_by_chat ON messages(conversation_id, id)')

    def connect(self):
        db = sqlite3.connect(str(self.path), timeout=10)
        db.execute('PRAGMA foreign_keys=ON')
        return db

    def new(self):
        cid = str(uuid.uuid4())
        now = datetime.now().isoformat(timespec='seconds')
        with self.connect() as db:
            db.execute('INSERT INTO conversations VALUES (?, ?, ?, ?)',
                       (cid, 'New conversation', now, now))
        return cid

    def list(self):
        with self.connect() as db:
            return db.execute('SELECT id, title FROM conversations ORDER BY updated_at DESC, rowid DESC').fetchall()

    def messages(self, cid):
        with self.connect() as db:
            return db.execute('SELECT speaker, content FROM messages WHERE conversation_id=? ORDER BY id', (cid,)).fetchall()

    def append(self, cid, who, content):
        now = datetime.now().isoformat(timespec='seconds')
        with self.connect() as db:
            db.execute('INSERT INTO messages(conversation_id,speaker,content,created_at) VALUES (?,?,?,?)',
                       (cid, who, content, now))
            if who == 'You':
                title = db.execute('SELECT title FROM conversations WHERE id=?', (cid,)).fetchone()
                if title and title[0] == 'New conversation':
                    db.execute('UPDATE conversations SET title=? WHERE id=?', (content[:35].replace('\n', ' ').strip(), cid))
            db.execute('UPDATE conversations SET updated_at=? WHERE id=?', (now, cid))

    def rename(self, cid, title):
        with self.connect() as db:
            db.execute('UPDATE conversations SET title=? WHERE id=?', (title, cid))

    def delete(self, cid):
        with self.connect() as db:
            db.execute('DELETE FROM conversations WHERE id=?', (cid,))

    def size_bytes(self):
        # Physical DB size; may include reusable space after deletions.
        return sum(p.stat().st_size for p in [self.path, Path(str(self.path)+'-wal'), Path(str(self.path)+'-shm')]
                   if p.exists())


def readable_size(n):
    return f'{n / (1024*1024):.2f} MB' if n >= 1024*1024 else f'{n / 1024:.1f} KB'


class Orbit:
    def __init__(self, root):
        self.root = root
        root.title('Orbit')
        root.geometry('1040x725')
        root.minsize(760, 550)
        root.configure(bg=BG)
        self.settings = read_settings()
        self.model = tk.StringVar(value=self.settings.get('model', DEFAULT_MODEL))
        self.manifest = tk.StringVar(value=self.settings.get('update_manifest') or DEFAULT_MANIFEST)
        self.auto_updates = tk.BooleanVar(value=self.settings.get('auto_check_updates', True))
        self.updates_status = tk.StringVar(value='Ready to check for updates')
        self.store = ConversationStore()
        conversations = self.store.list()
        # None means a new, unsaved draft. Don't create a record until the first message.
        self.conversation_id = conversations[0][0] if conversations else None
        self.turns = self.store.messages(self.conversation_id) if self.conversation_id else []
        self.chat_history = self.model_history()
        self.events = queue.Queue()
        self.busy = False
        self.busy_since = 0
        self.active_answer = ''
        self.thinking_visible = False
        self.pending_message = None
        self.view = None
        self.build_shell()
        self.show_chat()
        root.after(100, self.poll_events)
        if self.manifest.get().startswith('https://') and self.auto_updates.get():
            root.after(1600, lambda: self.check_update(silent=True))

    def build_shell(self):
        self.sidebar = tk.Frame(self.root, bg=SIDE, width=212)
        self.sidebar.pack(side='left', fill='y')
        self.sidebar.pack_propagate(False)
        top = tk.Frame(self.sidebar, bg=SIDE)
        top.pack(fill='x', padx=23, pady=(27, 36))
        label(top, 'orbit', size=22, weight='bold').pack(anchor='w')
        label(top, 'DESKTOP ASSISTANT', size=8, color=FAINT).pack(anchor='w', pady=(3, 0))
        # One primary action rather than separate chat-management buttons.
        self.nav_item('  + New chat', self.new_chat)
        label(self.sidebar, 'RECENT', size=9, color=FAINT).pack(anchor='w', padx=23, pady=(27, 8))
        self.chat_list = tk.Frame(self.sidebar, bg=SIDE)
        self.chat_list.pack(fill='x', padx=11)
        self.refresh_chat_list()
        tk.Frame(self.sidebar, bg=SIDE).pack(fill='both', expand=True)
        self.nav_settings = self.nav_item('  Settings', self.show_settings)
        foot = tk.Frame(self.sidebar, bg=SIDE)
        foot.pack(fill='x', padx=22, pady=24)
        self.side_status = label(foot, '●  Local assistant', size=9, color=ACCENT)
        self.side_status.pack(anchor='w')
        label(foot, 'Version ' + APP_VERSION, size=9, color=FAINT).pack(anchor='w', pady=(7,0))
        self.main = tk.Frame(self.root, bg=BG)
        self.main.pack(side='left', fill='both', expand=True)

    def nav_item(self, name, action):
        frame = tk.Frame(self.sidebar, bg=SIDE)
        frame.pack(fill='x', padx=11, pady=3)
        btn = tk.Button(frame, text=name, anchor='w', command=action, relief='flat', bd=0,
                        padx=16, pady=12, bg=SIDE, fg=MUTED, activebackground=INPUT,
                        activeforeground=TEXT, font=(FONT, 11), cursor='hand2')
        btn.pack(fill='x')
        return btn

    def model_history(self):
        return [{'role': 'user' if who == 'You' else 'assistant', 'content': content}
                for who, content in self.turns if who in ('You', 'Orbit')][-20:]

    def refresh_chat_list(self):
        for widget in self.chat_list.winfo_children():
            widget.destroy()
        for cid, title in self.store.list()[:12]:
            chosen = cid == self.conversation_id
            row = tk.Frame(self.chat_list, bg=INPUT if chosen else SIDE)
            row.pack(fill='x', pady=2)
            tk.Button(row, text=title, anchor='w',
                      command=lambda x=cid: self.open_chat(x),
                      relief='flat', bd=0, padx=10, pady=9,
                      bg=INPUT if chosen else SIDE, fg=TEXT if chosen else MUTED,
                      activebackground=INPUT, activeforeground=TEXT,
                      font=(FONT, 9), cursor='hand2').pack(side='left', fill='x', expand=True)
            # The three-dot menu is the only place for renaming or deleting a chat.
            tk.Button(row, text='⋯', command=lambda x=cid: self.chat_options(x),
                      relief='flat', bd=0, padx=9, pady=8,
                      bg=INPUT if chosen else SIDE, fg=MUTED,
                      activebackground=BORDER, activeforeground=TEXT,
                      font=(FONT, 12, 'bold'), cursor='hand2').pack(side='right')

    def chat_options(self, cid):
        menu = tk.Menu(self.root, tearoff=False, bg=PANEL, fg=TEXT,
                       activebackground=INPUT, activeforeground=TEXT,
                       relief='flat', bd=1, font=(FONT, 10))
        menu.add_command(label='Rename', command=lambda: self.rename_chat(cid))
        menu.add_command(label='Delete', command=lambda: self.delete_chat(cid))
        x, y = self.root.winfo_pointerxy()
        try:
            menu.tk_popup(x, y)
        finally:
            menu.grab_release()

    def rename_chat(self, cid):
        if self.busy:
            messagebox.showinfo('Orbit', 'Finish the current response first.')
            return
        row = next(((key, title) for key, title in self.store.list() if key == cid), None)
        if not row:
            return
        title = simpledialog.askstring('Rename chat', 'Conversation name:',
                                       initialvalue=row[1], parent=self.root)
        if title is None:
            return
        title = title.strip()
        if not title:
            messagebox.showwarning('Rename chat', 'Enter a name for this conversation.')
            return
        self.store.rename(cid, title[:100])
        self.refresh_chat_list()

    def open_chat(self, cid):
        if self.busy:
            messagebox.showinfo('Orbit', 'Finish the current response before switching chats.')
            return
        self.conversation_id = cid
        self.turns = self.store.messages(cid)
        self.chat_history = self.model_history()
        self.refresh_chat_list()
        self.show_chat()

    def new_chat(self):
        if self.busy:
            messagebox.showinfo('Orbit', 'Finish the current response before creating a chat.')
            return
        # An empty draft stays only in memory; clicking New chat repeatedly is safe.
        self.conversation_id = None
        self.turns = []
        self.chat_history = []
        self.refresh_chat_list()
        self.show_chat()

    def delete_chat(self, cid):
        if self.busy:
            messagebox.showinfo('Orbit', 'Finish the current response before deleting a chat.')
            return
        if not messagebox.askyesno('Delete conversation',
                'Permanently delete this conversation from this PC?', parent=self.root):
            return
        self.store.delete(cid)
        if self.conversation_id == cid:
            remaining = self.store.list()
            if remaining:
                self.open_chat(remaining[0][0])
            else:
                self.new_chat()
        else:
            self.refresh_chat_list()

    def select_nav(self, is_chat):
        self.nav_settings.configure(bg=SIDE if is_chat else INPUT,
                                    fg=MUTED if is_chat else TEXT)

    def clear_main(self):
        for child in self.main.winfo_children():
            child.destroy()

    def show_chat(self):
        # Chat widgets are recreated on navigation; messages are kept as structured turns.
        self.view = 'chat'
        self.select_nav(True)
        self.clear_main()
        wrap = tk.Frame(self.main, bg=BG)
        wrap.pack(fill='both', expand=True, padx=42, pady=(28, 24))
        header = tk.Frame(wrap, bg=BG)
        header.pack(fill='x', pady=(0, 20))
        label(header, 'Chat', size=19, weight='bold').pack(anchor='w')
        label(header, 'Ask a question, work through an idea, or get something done.',
              size=10, color=MUTED).pack(anchor='w', pady=(6, 0))
        tk.Frame(wrap, height=1, bg=BORDER).pack(fill='x', pady=(0, 12))
        body = tk.Frame(wrap, bg=BG)
        body.pack(fill='both', expand=True)
        self.chat = tk.Text(body, bg=BG, fg=TEXT, relief='flat', bd=0, wrap='word',
                            padx=4, pady=12, font=(FONT, 11), selectbackground='#40534d',
                            insertbackground=TEXT, cursor='arrow', spacing3=6,
                            highlightthickness=0)
        sb = tk.Scrollbar(body, command=self.chat.yview, bg=PANEL, troughcolor=BG,
                          activebackground=INPUT, relief='flat', bd=0)
        self.chat.configure(yscrollcommand=sb.set)
        sb.pack(side='right', fill='y')
        self.chat.pack(side='left', fill='both', expand=True)
        self.chat.tag_configure('speaker', foreground=ACCENT,
                                font=(FONT, 10, 'bold'), spacing1=14)
        self.chat.tag_configure('user_speaker', foreground=TEXT,
                                font=(FONT, 10, 'bold'), spacing1=14)
        self.chat.tag_configure('message', foreground=TEXT, lmargin1=0, lmargin2=0,
                                spacing3=8)
        self.chat.tag_configure('error', foreground=DANGER)
        self.chat.tag_configure('helper', foreground=MUTED)
        self.chat.tag_configure('thinking_indicator', foreground=ACCENT,
                                font=(FONT, 10, 'italic'))
        if not self.turns:
            # Display a welcome prompt without treating it as a saved AI message.
            self.insert_turn('Orbit', 'Hi. What are we working on today?')
        for speaker, msg in self.turns:
            self.insert_turn(speaker, msg)
        if self.busy:
            self.insert_turn('Orbit', self.active_answer, track_stream=True)
            if not self.active_answer:
                self.show_thinking_indicator()
        self.chat.configure(state='disabled')

        composer = tk.Frame(wrap, bg=PANEL, highlightbackground=BORDER,
                            highlightthickness=1)
        composer.pack(side='bottom', fill='x', pady=(14, 0))
        self.prompt = tk.Text(composer, height=3, bg=PANEL, fg=TEXT, insertbackground=TEXT,
                              relief='flat', bd=0, padx=16, pady=12,
                              font=(FONT, 11), wrap='word', undo=True,
                              highlightthickness=0)
        self.prompt.pack(side='left', fill='both', expand=True)
        self.prompt.bind('<Return>', self.enter_key)
        self.prompt.bind('<Control-Return>', lambda _: self.send())
        self.send_btn = tk.Button(composer, text='Send  ↗', command=self.send,
                                  bg=ACCENT, fg='#19231f', activebackground='#c3d7cf',
                                  activeforeground='#19231f', relief='flat', bd=0,
                                  padx=20, pady=9, font=(FONT, 10, 'bold'),
                                  cursor='hand2')
        self.send_btn.pack(side='right', padx=12, pady=12)
        self.send_btn.configure(state='disabled' if self.busy else 'normal')
        bottom = tk.Frame(wrap, bg=BG)
        bottom.pack(side='bottom', fill='x', pady=(10, 0))
        self.status = label(bottom, 'Ready', size=9, color=MUTED)
        self.status.pack(side='left')
        label(bottom, 'Enter to send  ·  Shift+Enter for new line',
              size=9, color=FAINT).pack(side='right')
        self.prompt.focus_set()

    def insert_turn(self, who, msg, track_stream=False):
        self.chat.configure(state='normal')
        self.chat.insert('end', who + '\n', 'user_speaker' if who == 'You' else 'speaker')
        self.chat.insert('end', msg, 'message')
        if not track_stream:
            self.chat.insert('end', '\n\n')
        self.chat.see('end')
        self.chat.configure(state='disabled')

    def show_thinking_indicator(self):
        """Keep the temporary activity text immediately below Orbit's name."""
        if self.view != 'chat' or self.active_answer:
            return
        self.chat.configure(state='normal')
        self.chat.insert('end', 'Thinking ·', 'thinking_indicator')
        self.thinking_visible = True
        self.chat.see('end')
        self.chat.configure(state='disabled')

    def clear_thinking_indicator(self):
        """Remove the placeholder before streaming actual response text."""
        if self.view != 'chat':
            return
        self.chat.configure(state='normal')
        ranges = self.chat.tag_ranges('thinking_indicator')
        if ranges:
            self.chat.delete(ranges[0], ranges[-1])
        self.chat.configure(state='disabled')
        self.thinking_visible = False

    def enter_key(self, event):
        if event.state & 0x1:  # Shift+Enter is a newline.
            return None
        self.send()
        return 'break'

    def send(self):
        if self.busy or self.view != 'chat':
            return
        msg = self.prompt.get('1.0', 'end-1c').strip()
        if not msg:
            return
        self.prompt.delete('1.0', 'end')
        # Save a chat only when its first real message is sent.
        if self.conversation_id is None:
            try:
                self.conversation_id = self.store.new()
            except (OSError, sqlite3.Error) as exc:
                messagebox.showerror('Chat history', 'Could not create conversation: ' + str(exc))
                return
        self.turns.append(('You', msg))
        try:
            self.store.append(self.conversation_id, 'You', msg)
            self.refresh_chat_list()
        except (OSError, sqlite3.Error) as exc:
            messagebox.showwarning('Chat history', 'Could not save your message: ' + str(exc))
        self.insert_turn('You', msg)
        self.busy = True
        self.busy_since = time.monotonic()
        self.active_answer = ''
        self.pending_message = msg
        self.send_btn.configure(state='disabled')
        self.insert_turn('Orbit', '', track_stream=True)
        self.show_thinking_indicator()
        model = self.model.get().strip() or DEFAULT_MODEL
        history = self.chat_history[-16:] + [{'role': 'user', 'content': msg}]

        def worker():
            try:
                payload = {
                    'model': model, 'stream': True,
                    'messages': [
                        {'role': 'system', 'content': (
                            'You are Orbit, a practical, friendly local desktop AI assistant. '
                            'Answer clearly and naturally. Help with writing, coding, planning, '
                            'and troubleshooting. You do not control apps or browse unless '
                            'those capabilities are really implemented. Be candid about limits.')}
                    ] + history,
                }
                req = urllib.request.Request('http://127.0.0.1:11434/api/chat',
                        data=json.dumps(payload).encode('utf-8'),
                        headers={'Content-Type': 'application/json'}, method='POST')
                with urllib.request.urlopen(req, timeout=180) as response:
                    for line in response:
                        if not line.strip():
                            continue
                        item = json.loads(line)
                        if item.get('error'):
                            raise RuntimeError(item['error'])
                        content = item.get('message', {}).get('content', '')
                        if content:
                            self.events.put(('chunk', content))
                        if item.get('done'):
                            break
                self.events.put(('done', None))
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode('utf-8', 'replace')[:300]
                self.events.put(('error', f'Ollama HTTP {exc.code}: {detail}. Check your model with: ollama list'))
            except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
                self.events.put(('error', 'Could not connect to local AI. Open Ollama and check: ollama list'))
            except Exception as exc:
                self.events.put(('error', f'{type(exc).__name__}: {exc}'))
        threading.Thread(target=worker, daemon=True).start()

    def poll_events(self):
        try:
            while True:
                kind, value = self.events.get_nowait()
                if kind == 'chunk':
                    self.active_answer += value
                    if self.view == 'chat':
                        self.clear_thinking_indicator()
                        self.chat.configure(state='normal')
                        self.chat.insert('end', value, 'message')
                        self.chat.see('end')
                        self.chat.configure(state='disabled')
                elif kind == 'error':
                    self.finish(False, value)
                elif kind == 'done':
                    self.finish(True)
        except queue.Empty:
            pass
        if self.busy and self.view == 'chat' and not self.active_answer:
            elapsed = int(time.monotonic() - self.busy_since)
            dots = '·' * (1 + int(time.monotonic() * 2) % 3)
            self.chat.configure(state='normal')
            ranges = self.chat.tag_ranges('thinking_indicator')
            if ranges:
                self.chat.delete(ranges[0], ranges[-1])
                self.chat.insert('end', f'Thinking {dots}  {elapsed}s', 'thinking_indicator')
                self.chat.see('end')
            self.chat.configure(state='disabled')
        elif self.busy and self.view == 'chat':
            self.status.configure(text='Responding', fg=MUTED)
        self.root.after(100, self.poll_events)

    def finish(self, success, error=''):
        if success and self.active_answer.strip():
            answer = self.active_answer
            self.chat_history.extend([
                {'role': 'user', 'content': self.pending_message},
                {'role': 'assistant', 'content': answer},
            ])
            self.chat_history = self.chat_history[-20:]
        else:
            answer = self.active_answer + ('\n' if self.active_answer else '') + (error or 'No response received.')
        self.turns.append(('Orbit', answer))
        try:
            self.store.append(self.conversation_id, 'Orbit', answer)
        except (OSError, sqlite3.Error) as exc:
            messagebox.showwarning('Chat history', 'Could not save Orbit’s reply: ' + str(exc))
        if self.view == 'chat':
            self.clear_thinking_indicator()
            self.chat.configure(state='normal')
            if error or not self.active_answer:
                self.chat.insert('end', error or 'No response received.', 'error')
            self.chat.insert('end', '\n\n')
            self.chat.see('end')
            self.chat.configure(state='disabled')
            self.send_btn.configure(state='normal')
            self.status.configure(text='Ready' if success else 'Connection issue — see above',
                                  fg=MUTED if success else DANGER)
            self.prompt.focus_set()
        self.busy = False
        self.pending_message = None
        self.refresh_chat_list()

    def show_settings(self):
        self.view = 'settings'
        self.select_nav(False)
        self.clear_main()
        page = tk.Frame(self.main, bg=BG)
        page.pack(fill='both', expand=True, padx=42, pady=30)
        label(page, 'Settings', size=19, weight='bold').pack(anchor='w')
        label(page, 'A few essentials. Everything else stays out of the way.',
              color=MUTED).pack(anchor='w', pady=(7, 24))
        tk.Frame(page, height=1, bg=BORDER).pack(fill='x', pady=(0, 24))
        label(page, 'Local AI', size=13, weight='bold').pack(anchor='w')
        label(page, 'Ollama model', color=MUTED, size=10).pack(anchor='w', pady=(14, 6))
        self.entry(page, self.model).pack(fill='x')
        label(page, 'Example: qwen3:4b   ·   Model must already be installed in Ollama.',
              color=FAINT, size=9).pack(anchor='w', pady=(7, 25))
        tk.Frame(page, height=1, bg=BORDER).pack(fill='x', pady=(0, 24))
        label(page, 'Conversation storage', size=13, weight='bold').pack(anchor='w')
        label(page, f'Saved locally on this PC  ·  {readable_size(self.store.size_bytes())}',
              color=MUTED, size=10).pack(anchor='w', pady=(12, 5))
        label(page, f'{len(self.store.list())} conversations  ·  ~/.orbit_desktop/conversations.db',
              color=FAINT, size=9).pack(anchor='w', pady=(0, 23))
        tk.Frame(page, height=1, bg=BORDER).pack(fill='x', pady=(0, 24))
        label(page, 'Updates', size=13, weight='bold').pack(anchor='w')
        label(page, 'Update source', color=MUTED).pack(anchor='w', pady=(14, 6))
        self.entry(page, self.manifest).pack(fill='x')
        box = tk.Checkbutton(page, text='Check for updates when Orbit opens',
                             variable=self.auto_updates, bg=BG, fg=TEXT,
                             activebackground=BG, activeforeground=TEXT,
                             selectcolor=PANEL, font=(FONT, 10), bd=0,
                             highlightthickness=0)
        box.pack(anchor='w', pady=(18, 20))
        actions = tk.Frame(page, bg=BG)
        actions.pack(fill='x')
        self.button(actions, 'Save settings', self.store_settings, primary=True).pack(side='left')
        self.button(actions, 'Check for update', self.check_update).pack(side='left', padx=(10, 0))
        self.update_label = label(page, color=MUTED, size=10, wraplength=580, justify='left')
        self.update_label.pack(anchor='w', pady=(19, 0))
        self.update_label.configure(text=self.updates_status.get())
        self.updates_status.trace_add('write', lambda *_: self.refresh_update_status())
        label(page, 'Updates are installed only after you approve. Restart to apply.',
              color=FAINT, size=9).pack(anchor='w', pady=(9, 0))

    def refresh_update_status(self):
        if self.view == 'settings' and self.update_label.winfo_exists():
            self.update_label.configure(text=self.updates_status.get())

    def entry(self, parent, variable):
        return tk.Entry(parent, textvariable=variable, bg=INPUT, fg=TEXT,
                        insertbackground=TEXT, relief='flat', highlightthickness=1,
                        highlightbackground=BORDER, highlightcolor=ACCENT,
                        font=(FONT, 11), bd=8)

    def button(self, parent, text, command, primary=False):
        return tk.Button(parent, text=text, command=command, relief='flat', bd=0,
                         bg=ACCENT if primary else INPUT, fg=SIDE if primary else TEXT,
                         activebackground='#c3d7cf' if primary else BORDER,
                         activeforeground=SIDE if primary else TEXT,
                         padx=18, pady=11, font=(FONT, 10, 'bold' if primary else 'normal'),
                         cursor='hand2')

    def store_settings(self):
        try:
            save_settings({'model': self.model.get().strip() or DEFAULT_MODEL,
                           'update_manifest': self.manifest.get().strip(),
                           'auto_check_updates': self.auto_updates.get()})
            self.updates_status.set('Settings saved.')
        except OSError as exc:
            messagebox.showerror('Could not save settings', str(exc))

    def check_update(self, silent=False):
        url = self.manifest.get().strip()
        if not url.startswith('https://'):
            if not silent:
                messagebox.showerror('Update source', 'Enter an HTTPS update manifest URL.')
            return
        self.updates_status.set('Checking for updates…')

        def worker():
            try:
                with urllib.request.urlopen(url, timeout=15) as response:
                    manifest = json.loads(response.read(100_000))
                version = str(manifest['version'])
                source = str(manifest['url'])
                digest = str(manifest['sha256']).lower()
                if not re.fullmatch('[a-f0-9]{64}', digest) or not source.startswith('https://'):
                    raise ValueError('Invalid update source or SHA-256 digest.')
                if not re.fullmatch(r'\d+\.\d+\.\d+', version):
                    raise ValueError('Invalid update version.')
                newer = tuple(map(int, version.split('.'))) > tuple(map(int, APP_VERSION.split('.')))
                if not newer:
                    self.root.after(0, lambda: self.updates_status.set('Up to date · v' + APP_VERSION))
                else:
                    self.root.after(0, lambda: self.offer_update(version, source, digest))
            except Exception as exc:
                detail = str(exc)
                self.root.after(0, lambda: self.updates_status.set('Update check failed: ' + detail))
        threading.Thread(target=worker, daemon=True).start()

    def offer_update(self, version, source, digest):
        self.updates_status.set(f'New version available: {version}')
        if not messagebox.askyesno('Orbit update',
            f'Install Orbit {version}?\n\nThe download will be checked against its SHA-256 hash.\nRestart Orbit to use it.\n\nOnly approve updates from a source you trust.'):
            return
        self.updates_status.set('Downloading update…')

        def worker():
            try:
                with urllib.request.urlopen(source, timeout=25) as response:
                    blob = response.read(2_000_001)
                if len(blob) > 2_000_000:
                    raise ValueError('Update is too large.')
                if hashlib.sha256(blob).hexdigest() != digest:
                    raise ValueError('SHA-256 mismatch. Update cancelled.')
                compile(blob, '<orbit-update>', 'exec')
                target = Path(__file__).resolve()
                backup = target.with_suffix(target.suffix + '.bak')
                temp = target.with_suffix(target.suffix + '.new')
                temp.write_bytes(blob)
                if target.exists():
                    backup.write_bytes(target.read_bytes())
                os.replace(temp, target)
                result = f'Installed {version}. Close and reopen Orbit. Backup saved.'
            except Exception as exc:
                result = 'Update failed: ' + str(exc)
            self.root.after(0, lambda: self.updates_status.set(result))
        threading.Thread(target=worker, daemon=True).start()


if __name__ == '__main__':
    root = tk.Tk()
    Orbit(root)
    root.mainloop()
