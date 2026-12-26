"""ULTRON NEXT desktop, local Windows client for the existing session."""
import math
import os
from queue import Empty
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox, simpledialog, ttk

from .desktop_session import Session
from .screen_review import ScreenReview
from . import screen_compare, voice_screen
from .screen_discussion import ScreenDiscussion, is_follow_up
from .screen_vision import Comparison, requested_mode, FollowUp, FOLLOW_SECONDS, ScreenError, follow_question
from .documents import is_document
from .windows_desktop import Tray, startup_path, startup

BG = "#0d121b"
SIDE = "#101923"
CARD = "#172332"
LINE = "#293949"
WHITE = "#eef5fb"
DIM = "#a2b6c8"
MINT = "#69eed4"
ORANGE = "#ffbf80"
BLUE = "#98bbff"
FONT = "Segoe UI"


def label(parent, text, size=10, color=WHITE, bold=False, **kw):
    return tk.Label(parent, text=text, bg=parent["bg"], fg=color, anchor="w",
                    font=(FONT, size, "bold" if bold else "normal"), **kw)


def button(parent, text, action, primary=False, **kw):
    return tk.Button(parent, text=text, command=action, font=(FONT, 10, "bold"),
                     bg=MINT if primary else CARD, fg=BG if primary else WHITE,
                     activebackground=BLUE if primary else LINE, activeforeground=BG if primary else MINT,
                     relief="flat", bd=0, padx=12, pady=8, cursor="hand2", **kw)


def icon(root):
    image = tk.PhotoImage(master=root, width=32, height=32)
    for y in range(32):
        for x in range(32):
            r = math.hypot(x-15.5, y-15.5)
            if r < 16:
                color = MINT if 12 < r < 14 or (x in (9,10,13,14,17,18,21,22)
                        and abs(y-16) <= (8 if 12 <= x <= 19 else 4)) else SIDE
                image.put(color, (x,y))
    return image


class Window:
    def __init__(self, root, session, tray=True):
        self.root, self.session = root, session
        self.data = {}
        self.busy = True
        self.voice = False
        self.phase = "Connecting"
        self.notes = []
        self.deadline = 0
        self.compact = False
        self.tray = None
        self.finished = False
        root.title("ULTRON NEXT")
        root.configure(bg=BG)
        root.geometry("984x686")
        root.minsize(810, 575)
        self.logo = icon(root)
        root.iconphoto(True, self.logo)
        self.sidebar = tk.Frame(root, bg=SIDE, width=191)
        self.sidebar.pack(side="left", fill="y")
        self.sidebar.pack_propagate(False)
        self.main = tk.Frame(root, bg=BG)
        self.main.pack(side="right", fill="both", expand=True)
        self.mini = tk.Frame(root, bg=BG)
        self.orb = tk.Canvas(self.sidebar, width=180, height=118, bg=SIDE, highlightthickness=0)
        self.orb.pack(pady=(12,0))
        label(self.sidebar,"U L T R O N",15,WHITE,True).pack()
        self.status = label(self.sidebar,self.phase,10,MINT)
        self.status.pack(pady=(2,22))
        self.nav = {}
        for page in ("Conversation","Memory","Activity","Settings"):
            b = button(self.sidebar, page, lambda p=page: self.show(p), anchor="w")
            b.pack(fill="x", padx=12, pady=2)
            self.nav[page] = b
        button(self.sidebar, "Quit ULTRON", self.quit).pack(side="bottom",fill="x",padx=12,pady=(6,18))
        button(self.sidebar,"Compact window",self.toggle).pack(side="bottom",fill="x",padx=12)
        self.model = label(self.sidebar,"Connecting",9,DIM)
        self.model.pack(side="bottom",pady=14)
        top = tk.Frame(self.main,bg=BG)
        top.pack(fill="x",padx=26,pady=(22,14))
        self.title = label(top,"Conversation",19,WHITE,True)
        self.title.pack(side="left")
        self.notebook = label(top,"",10,MINT)
        self.notebook.pack(side="right")
        self.footer = label(self.main,"Starting local assistant...",9,DIM,wraplength=540)
        self.footer.pack(side="bottom",fill="x",padx=26,pady=(4,12))
        self.pages = {p:tk.Frame(self.main,bg=BG) for p in self.nav}
        self.screen = ScreenReview(self)
        self.conversation()
        self.memory()
        self.activity()
        self.settings()
        self.small()
        self.show("Conversation")
        root.protocol("WM_DELETE_WINDOW",self.hide)
        root.bind("<Escape>",lambda e:self.screen.cancel() if self.screen.waiting else self.silence())
        root.bind("<Control-space>",lambda e:self.microphone())
        root.bind("<Control-i>",lambda e:self.session.interrupt.set() if self.phase=="Speaking" else None)
        if tray:
            try:
                self.tray = Tray(root, session.post)
            except (OSError, AttributeError):
                self.log("Tray unavailable. Closing minimizes this window.")
        self.animate()
        self.drain()

    def conversation(self):
        frame = self.pages["Conversation"]
        actions = tk.Frame(frame,bg=BG)
        actions.pack(fill="x",side="bottom",pady=(8,0))
        self.draft = tk.StringVar(master=self.root)
        self.draft.trace_add("write", lambda *_: self.session.drafting.set() if self.draft.get() else self.session.drafting.clear())
        self.entry = tk.Entry(actions,textvariable=self.draft,font=(FONT,12),bg=CARD,fg=WHITE,insertbackground=MINT,
                              relief="flat",highlightthickness=1,highlightbackground=LINE,highlightcolor=MINT)
        self.entry.pack(side="left",fill="x",expand=True,ipady=9)
        self.entry.bind("<Return>",lambda e:self.send())
        button(actions,"Send",self.send,True).pack(side="left",padx=7)
        self.mic = button(actions,"Start voice",self.microphone)
        self.mic.pack(side="left")
        self.approval = tk.Frame(frame,bg=CARD,padx=10,pady=8)
        self.countdown = label(self.approval,"",10,ORANGE,True)
        self.countdown.pack(side="left")
        button(self.approval,"Approve",lambda:self.decide(True),True).pack(side="right")
        button(self.approval,"Decline",lambda:self.decide(False)).pack(side="right",padx=6)
        bar = tk.Frame(frame,bg=BG)
        bar.pack(fill="x",pady=(0,10))
        for name, action in [("New chat","start a new chat"),("Check in","/checkin"),("Continue","/continue")]:
            button(bar,name,lambda a=action:self.submit(a)).pack(side="left",padx=(0,5))
        self.screen_button = button(bar,"Ask screen ▾",self.screen.choose)
        self.screen_button.pack(side="left")
        button(bar,"Interrupt",self.interrupt).pack(side="right")
        self.discussion = None
        self.discussion_generation = 0
        self.session.sync_discussion(None)
        self.follow_bar = tk.Frame(frame,bg=BG)
        button(self.follow_bar,"Ask follow-up",self.ask_follow).pack(side="left")
        button(self.follow_bar,"Check again",self.screen.compare).pack(side="left",padx=4)
        button(self.follow_bar,"End",self.end_follow).pack(side="right")
        self.follow_label = label(self.follow_bar,"",10,MINT,False)
        self.follow_label.pack(side="left",padx=8)
        self.chat = tk.Text(frame,bg=SIDE,fg=WHITE,font=(FONT,11),wrap="word",relief="flat",
                            padx=20,pady=14,insertwidth=0,state="disabled",cursor="arrow")
        scroll = ttk.Scrollbar(frame,command=self.chat.yview)
        scroll.pack(side="right",fill="y")
        self.chat.configure(yscrollcommand=scroll.set)
        self.chat.pack(fill="both",expand=True)
        for tag,color in [("You",BLUE),("ULTRON",MINT),("Update",ORANGE)]:
            self.chat.tag_configure(tag,foreground=color,font=(FONT,9,"bold"),spacing1=9,spacing3=3)
        self.chat.tag_configure("body",spacing3=9,spacing2=2)

    def memory(self):
        frame = self.pages["Memory"]
        top = tk.Frame(frame,bg=BG)
        top.pack(fill="x",pady=(0,10))
        self.history_button = button(top,"Conversation memory",self.toggle_history)
        self.history_button.pack(side="right")
        label(top,"Notes and saved discussions",11,DIM).pack(side="left")
        self.backup_state = {}
        filters = tk.Frame(frame,bg=BG)
        filters.pack(fill="x",pady=(0,8))
        self.query = tk.Entry(filters,font=(FONT,11),bg=CARD,fg=WHITE,insertbackground=MINT,relief="flat",width=10)
        self.query.pack(side="left",fill="x",expand=True,ipady=8)
        self.query.bind("<Return>",lambda event:self.note_action("search"))
        for caption,op in [("Search","search"),("Review","review"),("Pin / unpin","pin"),("Backups","backup")]:
            button(filters,caption,lambda x=op:self.note_action(x)).pack(side="left",padx=(4,0))
        bar = tk.Frame(frame,bg=BG)
        bar.pack(side="bottom",fill="x",pady=10)
        self.kind = ttk.Combobox(bar,state="readonly",width=13,values=(
            "fact","preference","experience","procedure","goal","intention","unfinished"))
        self.kind.current(0)
        self.kind.pack(side="left",padx=(0,8))
        for name,op in [("Add note","add"),("Edit","edit"),("Forget","forget"),("Refresh","list")]:
            button(bar,name,lambda x=op:self.note_action(x),op=="add").pack(side="left",padx=3)
        self.detail = label(frame,"Select a note to read it.",10,DIM,wraplength=540,justify="left")
        self.detail.pack(side="bottom",fill="x",pady=8)
        self.listbox = tk.Listbox(frame,bg=SIDE,fg=WHITE,font=(FONT,11),relief="flat",bd=0,
                            selectbackground=LINE,selectforeground=MINT,activestyle="none",exportselection=False)
        self.listbox.pack(fill="both",expand=True)
        self.listbox.bind("<<ListboxSelect>>",self.select_note)

    def activity(self):
        page = self.pages["Activity"]
        label(page,"This session only    /    Latest activity first",10,DIM).pack(fill="x",pady=(0,12))
        button(page,"Review conversation and approvals",lambda:self.show("Conversation")).pack(side="bottom",fill="x",pady=8)
        self.feed = tk.Listbox(page,bg=SIDE,fg=WHITE,font=(FONT,11),relief="flat",bd=0,
                               selectbackground=LINE,selectforeground=MINT)
        self.feed.pack(fill="both",expand=True)

    def settings(self):
        page = self.pages["Settings"]
        self.controls = {}
        for name, desc, fn in [
            ("Windows awareness","App category and idle time, only this session",self.observation),
            ("Proactive check-ins","One per day at most. Daily chat needs check-ins on.",lambda:self.setting("initiative")),
            ("Reminder delivery","Pause or resume the existing scheduler",lambda:self.setting("scheduler")),
            ("Start at sign-in","Start in the tray with the microphone off",self.autostart)]:
            row = tk.Frame(page,bg=SIDE,padx=12,pady=9)
            row.pack(fill="x",pady=3)
            b = button(row,"...",fn)
            b.pack(side="right")
            self.controls[name]=b
            label(row,name,11,WHITE,True).pack(fill="x")
            label(row,desc,9,DIM).pack(fill="x")
        bar = tk.Frame(page,bg=BG)
        bar.pack(fill="x",pady=12)
        self.daily = button(bar,"Daily chat",self.toggle_daily)
        self.daily.pack(side="right")
        self.period = ttk.Combobox(bar,state="readonly",width=11,values=("anytime","morning","afternoon","evening"))
        self.period.pack(side="right",padx=4)
        self.period.bind("<<ComboboxSelected>>", lambda e:self.submit("/initiative "+self.period.get()))
        self.choices = {}
        for name,values in [("language",("auto","english","tamil","tanglish")),("style",("balanced","focused","playful"))]:
            label(bar,name.title(),10,DIM).pack(side="left",padx=5)
            box=ttk.Combobox(bar,state="readonly",width=11,values=values)
            box.pack(side="left",padx=4)
            box.bind("<<ComboboxSelected>>", lambda e,n=name:self.submit("/"+n+" "+e.widget.get()))
            self.choices[name]=box
        label(page,"Voice starts manually. Anyone nearby can speak. Esc stops voice. Closing hides the app when the tray is available. Quit ULTRON stops the session.",10,DIM,wraplength=540,justify="left").pack(fill="x")
        self.start_label()

    def small(self):
        self.mini_state=label(self.mini,"ULTRON",11,MINT,True)
        self.mini_state.pack(side="left",padx=10)
        button(self.mini,"Open",self.toggle).pack(side="right",padx=5)
        self.mini_mic=button(self.mini,"Start voice",self.microphone)
        self.mini_mic.pack(side="right")

    def show(self, name):
        self.page=name
        for key, frame in self.pages.items():
            frame.pack_forget()
            self.nav[key].configure(bg=LINE if key==name else SIDE,fg=MINT if key==name else DIM)
        self.title.configure(text=name)
        self.pages[name].pack(fill="both",expand=True,padx=26,pady=(0,6))
        if name=="Memory":
            self.note_action("list")
        if name=="Conversation":
            self.entry.focus_set()

    def say(self,who,text):
        self.chat.configure(state="normal")
        self.chat.insert("end",who.upper()+"\n",who)
        self.chat.insert("end",text.strip()+"\n","body")
        if int(self.chat.index("end-1c").split(".")[0])>900:
            self.chat.delete("1.0","100.0")
        self.chat.configure(state="disabled")
        self.chat.see("end")

    def log(self,text):
        self.feed.insert(0,time.strftime("%H:%M:%S")+"    "+text[:110])
        self.feed.delete(200,"end")
        self.footer.configure(text=text[:145])

    def submit(self, item):
        if self.busy or self.finished or self.session.closing.is_set():
            self.footer.configure(text="Wait for the current request or stop voice first.")
            return False
        if not (isinstance(item,tuple) and item[0]=="screen" and isinstance(item[1],(FollowUp, Comparison))):
            self.end_follow()
        self.busy=True
        self.deadline=0
        self.approval.pack_forget()
        self.phase="Working" if isinstance(item,tuple) else "Thinking"
        if isinstance(item,str) and item.casefold() in {"voice on","start voice","/voice on","voice english","voice tamil","voice tanglish"}:
            self.voice=True
            self.session.stop_voice.clear()
            self.session.interrupt.clear()
            self.phase="Starting voice"
        if not isinstance(item,tuple) or item[0]!="list":
            self.log(self.phase)
        self.entry.configure(state="disabled")
        self.session.inputs.put(item)
        return True

    def end_follow(self):
        self.discussion = None
        if isinstance(getattr(self, "discussion_generation", None), int):
            self.discussion_generation += 1
        session = getattr(self, "session", None)
        if session is not None and hasattr(session, "sync_discussion"):
            generation = (self.discussion_generation
                          if isinstance(getattr(self, "discussion_generation", None), int) else None)
            session.sync_discussion(None, generation=generation)
        self.follow_bar.pack_forget()
        if self.screen.comparing is True and self.screen.waiting:
            self.screen.cancel("Screen discussion ended.")
        elif isinstance(self.screen.preview, FollowUp):
            self.screen.preview.discard()

    def remember_screen(self, answer):
        preview = self.screen.preview
        generation = (self.discussion_generation
                      if isinstance(getattr(self, "discussion_generation", None), int) else None)
        if isinstance(preview, Comparison):
            if (isinstance(self.discussion, ScreenDiscussion) and preview.current
                    and (preview.discussion_id is None or preview.discussion_id == self.discussion.discussion_id)):
                self.discussion.record_comparison(preview.current, answer)
                if hasattr(self, "session") and hasattr(self.session, "sync_discussion"):
                    self.session.sync_discussion(self.discussion, provider=self.data.get("provider", "ollama"),
                                                 generation=generation)
            return
        if isinstance(preview, FollowUp):
            if (isinstance(self.discussion, ScreenDiscussion)
                    and (preview.discussion_id is None or preview.discussion_id == self.discussion.discussion_id)):
                self.discussion.record_followup(preview.question, answer)
                if hasattr(self, "session") and hasattr(self.session, "sync_discussion"):
                    self.session.sync_discussion(self.discussion, provider=self.data.get("provider", "ollama"),
                                                 generation=generation)
            return
        self.discussion = ScreenDiscussion.start(self.data["scope"], answer)
        if hasattr(self, "session") and hasattr(self.session, "sync_discussion"):
            self.session.sync_discussion(self.discussion, provider=self.data.get("provider", "ollama"),
                                         generation=generation)
        self.follow_bar.pack(fill="x",side="bottom",before=self.chat,pady=4)

    def ask_follow(self):
        line = self.entry.get().strip()
        info = self.discussion
        if not line:
            self.footer.configure(text="Type your question first, then click Ask follow-up.")
            self.entry.focus_set()
            return
        if self.busy or self.screen.waiting:
            return
        active = (
            isinstance(info, ScreenDiscussion)
            and self.screen.allowed()
            and info.is_active(self.data["scope"], self.data.get("provider", "ollama"))
        )
        if not active:
            self.end_follow()
            self.footer.configure(text="Ask about your screen again to start a new discussion.")
            return
        try:
            request = FollowUp(
                info.scope, info.expires, info.context(), line, discussion_id=info.discussion_id,
            )
            request.generation = self.discussion_generation
        except ScreenError as exc:
            self.footer.configure(text=str(exc))
            return
        if self.submit(("screen",request)):
            self.screen.preview = request
            self.screen.waiting = self.screen.sent = True
            self.say("You",line)
            self.draft.set("")
            self.phase = "Analyzing screen"
            self.footer.configure(text="Using the previous explanation only. No new capture.")

    def send(self):
        line=self.entry.get().strip()
        if line.casefold()=="quit":
            self.quit()
        elif self.discussion and screen_compare.requested(line):
            self.screen.compare()
        elif line and not is_document(line) and (mode := requested_mode(line)):
            self.screen.start(mode)
        elif line and self.discussion and not is_document(line) and is_follow_up(line):
            self.ask_follow()
        elif line and self.submit(line):
            self.say("You", "Document submitted for local review" if is_document(line) else line)
            self.entry.configure(state="normal")
            self.entry.delete(0,"end")
            self.entry.configure(state="disabled")
        return "break"

    def decide(self, yes):
        if self.deadline>time.monotonic() and self.submit(("decision",self.deadline,yes)):
            self.say("You","Approve" if yes else "Decline")
            self.log("Approval submitted" if yes else "Declined")

    def select_note(self,event=None):
        sel=self.listbox.curselection()
        if sel and sel[0]<len(self.notes):
            note=self.notes[sel[0]]
            self.detail.configure(text=note["text"])
            return note

    def backup_options(self):
        state = self.backup_state
        if not state.get("available"):
            self.footer.configure(text="Encrypted backups require Windows, local SQLite and Python 3.11+.")
            return
        window = tk.Toplevel(self.root)
        window.title("Encrypted SQLite backups")
        window.configure(bg=SIDE)
        window.transient(self.root)
        window.grab_set()
        when = state["last_verified"]
        stamp = time.strftime("%d %b %Y %H:%M",time.localtime(when)) if when else "None yet"
        label(window,"All notebooks · Windows account encryption",12,MINT,True).pack(padx=18,pady=12)
        label(window,"Backups are stored beside the database as .dpapi files. Keep access to this Windows "
              "account and computer. This does not encrypt the live database. Older backups can retain "
              "forgotten notes. Daily backups run while ULTRON is open and stop at 20 files. "
              "Move older files to safe storage to free space.",10,WHITE,wraplength=425,justify="left").pack(padx=18)
        label(window,"Last verified backup · "+stamp,10,DIM).pack(pady=(12,4))
        label(window,"Last result · "+state["outcome"].split(".")[-1],10,DIM).pack()
        def choose(action):
            window.destroy()
            self.submit(("backup",self.data["scope"],action))
        row = tk.Frame(window,bg=SIDE)
        row.pack(padx=18,pady=15)
        button(row,"Back up now",lambda:choose("create"),True).pack(side="left")
        action = "disable" if state["enabled"] else "enable"
        button(row,action.title()+" daily backups",lambda:choose(action)).pack(side="left",padx=5)
        button(row,"Close",window.destroy).pack(side="left")

    def note_action(self,op):
        if not self.data or self.busy:
            self.footer.configure(text="Use Refresh when the assistant is ready.")
            return
        scope=self.data["scope"]
        if op=="backup":
            self.backup_options()
            return
        if op=="search":
            if len(self.query.get()) > 500:
                self.footer.configure(text="Keep the search under 500 characters.")
                return
            self.submit(("search",scope,self.query.get().strip()))
            return
        self.query.delete(0,"end")
        if op in {"list","review"}:
            self.submit((op,scope))
            return
        row=self.select_note()
        if op!="add" and not row:
            self.footer.configure(text="Select a note first.")
            return
        if op=="pin":
            self.submit(("pin",scope,row))
            return
        if op=="forget":
            if messagebox.askyesno("Forget this note?",row["text"]+"\n\nThis also clears recent local chat for this notebook.",parent=self.root):
                self.submit((op,scope,row,""))
            return
        value=simpledialog.askstring("Memory", "Note for "+scope+" (up to 500 characters)",
                  initialvalue=row["text"] if op=="edit" else "",parent=self.root)
        if value and value.strip():
            self.submit((op,scope,self.kind.get() if op=="add" else row,value.strip()))

    def toggle_history(self):
        if self.data and not self.busy:
            self.show("Conversation")
            self.submit("disable conversation memory" if self.data["continuity"] else "enable conversation memory")

    def toggle_daily(self):
        if self.data and not self.busy:
            self.show("Conversation")
            self.submit("disable daily conversations" if self.data["daily"] else "enable daily conversations")

    def setting(self,kind):
        if not self.data or self.busy:
            return
        if kind=="initiative":
            self.show("Conversation")
            self.submit("stop checking in" if self.data["initiative"] else "enable check-ins")
        else:
            self.submit("resume" if self.data["paused"] else "pause")

    def observation(self):
        if self.data and not self.busy:
            self.show("Conversation")
            self.submit("stop observing" if self.data["observing"] else "enable observation")

    def start_label(self):
        self.controls["Start at sign-in"].configure(text="Disable" if startup_path().is_file() else "Enable")

    def autostart(self):
        enable=not startup_path().is_file()
        detail=("Create a Windows Startup shortcut for this account? Voice and observation stay off."
                if enable else "Remove this app's Windows Startup shortcut?")
        if not messagebox.askyesno("Sign-in preference",detail,parent=self.root):
            return
        try:
            startup(enable)
            self.log("Sign-in preference updated.")
        except (OSError,subprocess.SubprocessError):
            self.log("Could not verify the shortcut. Check your Windows Startup folder.")
        self.start_label()

    def toggle(self):
        if self.compact:
            self.mini.pack_forget()
            self.sidebar.pack(side="left",fill="y")
            self.main.pack(side="right",fill="both",expand=True)
            self.root.minsize(810,575)
            self.root.geometry(self.geometry)
            self.root.attributes("-topmost",False)
        else:
            self.geometry=self.root.geometry()
            self.sidebar.pack_forget()
            self.main.pack_forget()
            self.root.minsize(376,72)
            self.root.geometry("390x74")
            self.mini.pack(fill="both",expand=True)
            self.root.attributes("-topmost",True)
        self.compact=not self.compact

    def restore(self):
        if self.compact:
            self.toggle()
        self.root.deiconify()
        self.root.lift()

    def hide(self):
        self.screen.cancel()
        self.end_follow()
        self.silence()
        if self.tray and self.tray.update("Open ULTRON NEXT"):
            self.root.withdraw()
        else:
            self.root.iconify()

    def microphone(self):
        if self.voice:
            self.silence()
        elif self.data.get("pending"):
            self.footer.configure(text="Resolve the current request first.")
        elif self.data.get("provider")=="gemini":
            self.footer.configure(text="Switch to local Ollama before using voice.")
        else:
            self.submit("voice on")

    def interrupt(self):
        if self.screen.waiting:
            self.screen.cancel()
            return
        if self.phase=="Speaking":
            self.session.interrupt.set()

    def silence(self):
        if self.voice and self.screen.voice_request:
            self.screen.cancel()
        if self.voice:
            self.session.stop_voice.set()
            self.phase="Stopping voice"

    def quit(self):
        self.end_follow()
        self.screen.cancel()
        if not self.session.closing.is_set():
            self.silence()
            self.session.close()
            self.phase="Closing"
            self.footer.configure(text="Finishing the current operation and releasing devices...")
        if self.finished:
            if self.tray:
                self.tray.close()
            for timer in self.root.tk.call("after","info"):
                self.root.after_cancel(timer)
            self.root.destroy()

    def ready(self,data):
        previous=self.data
        self.data=data
        if self.discussion and (data["scope"] != self.discussion["scope"] or data["provider"] != "ollama" or data["pending"]):
            self.end_follow()
        elif previous and (previous["scope"], previous["provider"]) != (data["scope"], data["provider"]):
            self.end_follow()
        self.busy=self.voice=False
        self.entry.configure(state="normal")
        self.deadline=data["deadline"]
        self.screen_button.configure(state="normal" if self.screen.allowed() else "disabled")
        self.phase="Ready"
        if not previous:
            self.say("ULTRON","Hello, "+data["owner"]+". What would you like to do?")
            self.log("Local session ready. Microphone and observation are off.")
        if previous and (previous["scope"],previous["provider"])!=(data["scope"],data["provider"]):
            self.notes=[]
            self.listbox.delete(0,"end")
            self.detail.configure(text="")
            self.chat.configure(state="normal")
            self.chat.delete("1.0","end")
            self.chat.configure(state="disabled")
        self.model.configure(text=("Local  /  Ollama" if data["provider"]=="ollama" else "Cloud  /  Gemini"))
        focus = "Focus off" if data["focus"] == "off" else data["focus"].title() + " focus"
        self.notebook.configure(text=data["scope"]+"   /   "+focus)
        for key,box in self.choices.items():
            box.set(data[key])
        for name,key in [("Windows awareness","observing"),("Proactive check-ins","initiative")]:
            self.controls[name].configure(text="Disable" if data[key] else "Enable")
        self.controls["Reminder delivery"].configure(text="Resume" if data["paused"] else "Pause")
        self.history_button.configure(text="Turn conversation memory " + ("off" if data["continuity"] else "on"),
                                      state="normal" if data["provider"] == "ollama" else "disabled")
        self.period.set(data["period"])
        self.daily.configure(text="Daily chat on" if data["daily"] else "Daily chat off")
        if data["pending"]:
            self.restore()
            self.show("Conversation")
            if self.deadline>time.monotonic():
                self.approval.pack(side="bottom",fill="x",pady=6,before=self.chat)
                self.phase="Approval"
            self.log("Your response is needed in Conversation.")
        elif self.footer["text"] in ("Thinking","Working","Starting voice"):
            self.log("Ready")

    def handle(self,event,value):
        if event=="voice_screen":
            voice_screen.review(self,value)
        elif event=="voice_screen_stop":
            if self.screen.voice_request is value:
                self.screen.cancel()
                if self.screen.sent:
                    self.screen.finish()
        elif event=="screen_reply":
            preview = self.screen.preview
            if (preview and not preview.cancel.is_set()
                    and self.data.get("provider") == "ollama"
                    and getattr(preview, "generation", self.discussion_generation) == self.discussion_generation):
                if isinstance(preview, (FollowUp, Comparison)):
                    if (not isinstance(self.discussion, ScreenDiscussion)
                            or not self.discussion.is_active(self.data["scope"], self.data["provider"])
                            or (getattr(preview, "discussion_id", None) not in (None, self.discussion.discussion_id))):
                        return
                self.say("ULTRON",value)
                self.remember_screen(value)
                self.log("Local screen answer received")
        elif event=="screen_end":
            if self.screen.preview and self.screen.preview.cancel.is_set():
                self.log("Screen analysis cancelled")
            elif self.phase=="Analyzing screen" and self.footer["text"].startswith("Local screen analysis in progress"):
                self.log("Screen analysis ended")
            self.screen.finish()
        elif event=="ready":
            self.ready(value)
        elif event=="restore":
            self.restore()
        elif event=="closed":
            self.finished=True
            self.busy=True
            self.phase="Offline"
            if self.session.closing.is_set():
                self.quit()
        elif event=="audio":
            if not self.session.stop_voice.is_set():
                self.phase=value
        elif event=="clear":
            self.end_follow()
            self.chat.configure(state="normal")
            self.chat.delete("1.0","end")
            self.chat.configure(state="disabled")
            self.notes=[]
            self.listbox.delete(0,"end")
            self.detail.configure(text="")
        elif event=="backup_status":
            self.backup_state=value
        elif event=="backup_result":
            if "result" in value:
                success=value["result"]=="verified"
                message=("Verified encrypted backup · "+value["file"]) if success else (
                    "Backup limit reached. Move older files to safe storage." if value["result"]=="full"
                    else "Could not verify the backup. Check storage and Windows account access.")
                self.backup_state["outcome"]="backup."+value["result"]
                if success:
                    self.backup_state["last_verified"]=time.time()
            else:
                self.backup_state=value
                message="Daily backups enabled" if value["enabled"] else "Daily backups disabled"
            self.log(message)
            self.detail.configure(text=message)
        elif event=="notes":
            scope,rows=value
            if scope==self.data.get("scope"):
                self.notes=rows
                self.listbox.delete(0,"end")
                self.detail.configure(text="Select a note to read it." if rows else "No notes in this view. Refresh to show all.")
                for row in rows:
                    flag=("★ " if row.get("pinned") else "") + (row["review"]+" · " if row.get("review") else "")
                    stamp=time.strftime("%d %b %y",time.localtime(row["created"]))
                    self.listbox.insert("end",flag+row["kind"].upper()+" · "+stamp+"    "+row["text"][:88])
        elif event in {"message","notice","reply","heard","error","checkin"}:
            self.say({"reply":"ULTRON","checkin":"ULTRON","heard":"You"}.get(event,"Update"),value)
            if event=="error":
                self.restore()
            if event in {"notice","checkin"} and self.tray:
                self.tray.update("New update",True)
            action={"checkin":"New check-in","notice":"New reminder or check-in","reply":"Reply received","heard":"Voice input received",
                    "error":value}.get(event)
            if event=="message":
                if value.startswith(("Note ","Request expired","That approval expired","Plan cancelled")):
                    action=value
                for prefix,description in (
                    ("Checking the request","Planning locally"), ("Proposed plan","Plan ready for review"),
                    ("Reminder scheduled","Reminder scheduled"), ("Voice enabled","Voice session started"),
                    ("Voice off","Microphone released"), ("Step ","Plan step reported"),
                    ("Enabled:","Check-in settings reviewed"), ("Observation","Awareness settings changed"),
                    ("Saved for future","Preference saved"), ("New chat","Started a new conversation"),
                    ("Focus ","Focus status updated"), ("Cancelled.","Request cancelled")):
                    if value.startswith(prefix):
                        action=description
                        break
            if action:
                self.log(action)

    def drain(self):
        for _ in range(60):
            try:
                event,value=self.session.events.get_nowait()
            except Empty:
                break
            self.handle(event,value)
            if self.finished and self.session.closing.is_set():
                return
        self.root.after(55,self.drain)

    def animate(self):
        now=time.monotonic()
        if self.discussion:
            seconds = math.ceil(self.discussion["expires"]-now)
            if seconds <= 0:
                self.end_follow()
            else:
                self.follow_label.configure(text=f"Screen answer only · {seconds//60}:{seconds%60:02d}")
        if self.deadline:
            remain=math.ceil(self.deadline-now)
            self.countdown.configure(text=f"Approval requested   {remain}s")
            if remain<=0:
                self.approval.pack_forget()
                self.deadline=0
                self.phase="Ready"
                self.log("Approval expired. Submit a new request.")
        color={"Listening":ORANGE,"Speaking":BLUE,"Approval":ORANGE,"Offline":DIM}.get(self.phase,MINT)
        self.status.configure(text=self.phase,fg=color)
        self.mini_state.configure(text="ULTRON   "+self.phase,fg=color)
        for b in (self.mic,self.mini_mic):
            b.configure(text="Stop voice" if self.voice else "Start voice",fg=ORANGE if self.voice else MINT)
        if self.root.state()=="normal" and not self.compact:
            orb=self.orb
            orb.delete("all")
            speed=1 if self.busy else .25
            for radius,stroke in [(51,"#203947"),(45,"#225253"),(37,"#338279")]:
                orb.create_oval(90-radius,59-radius,90+radius,59+radius,outline=stroke)
            for angle in (0,180):
                orb.create_arc(45,14,135,104,start=angle+now*85*speed,extent=65,style="arc",outline=color,width=2)
            for i in range(-4,5):
                h=(6-abs(i))*(2.7+math.sin(now*7*speed+i*.9)*1.6)
                orb.create_line(90+i*5,59-h,90+i*5,59+h,width=3,fill=color,capstyle="round")
        self.root.after(80 if self.busy else 160,self.animate)


def main():
    root=tk.Tk()
    session=Session()
    app=Window(root,session)
    if "--tray" in sys.argv and app.tray:
        app.hide()
    worker=threading.Thread(target=session.worker,daemon=True)
    worker.start()
    try:
        root.mainloop()
    finally:
        session.close()
        worker.join(timeout=12)
