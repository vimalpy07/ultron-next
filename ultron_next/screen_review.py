"""Windows desktop consent and one-shot screen preview."""
import io
from time import monotonic
import tkinter as tk
from tkinter import messagebox, ttk
from . import screen_help
from . import screen_vision as vision
from .screen_discussion import ScreenDiscussion


MODES = {
    "window": ("Active window", "ULTRON will hide and capture only the window that comes to the front. "
               "Put your target app directly behind ULTRON first. Check that the preview shows the right window."),
    "region": ("Select region", "ULTRON will hide and freeze your primary display once in memory. "
               "Drag over the part you want to share. Only the cropped image can go to Ollama."),
    "screen": ("Full screen", "ULTRON will hide and take one image of your primary display. "
               "Other visible windows may also be captured."),
}


class ScreenReview:
    def __init__(self, app):
        self.app = app
        self.dialog = self.preview = self.timer = None
        self.waiting = False
        self.sent = False
        self.voice_request = None
        self.mode = "screen"
        self.comparing = False
        self.source = self.canvas = self.box = None
        self.selection_end = 0
        self.help_choice = None
        self.personalize = None

    def allowed(self):
        app = self.app
        return (app.data.get("provider") == "ollama" and not app.data.get("pending")
                and (not app.voice or (self.voice_request is not None
                     and not app.session.stop_voice.is_set()
                     and monotonic() < self.voice_request.deadline))
                and not app.finished and not app.session.closing.is_set())

    def choose(self):
        if self.waiting or self.app.busy or not self.allowed():
            return
        anchor = self.app.screen_button
        if not hasattr(self,"menu"):
            self.menu = tk.Menu(anchor,tearoff=False,bg="#172332",fg="#eef5fb",
                                activebackground="#69eed4",activeforeground="#0d121b",
                                font=("Segoe UI",11))
            for mode,(label,_) in MODES.items():
                self.menu.add_command(label=label, command=lambda m=mode:self.start(m))
        try:
            self.menu.tk_popup(anchor.winfo_rootx(),anchor.winfo_rooty()+anchor.winfo_height())
        finally:
            self.menu.grab_release()

    def compare(self):
        info = self.app.discussion
        active = (
            info.is_active(self.app.data["scope"], self.app.data.get("provider", "ollama"))
            if isinstance(info, ScreenDiscussion)
            else bool(info and info["scope"] == self.app.data["scope"] and monotonic() < info["expires"])
        )
        if not active:
            self.app.footer.configure(text="Start with a new screen explanation first.")
            return
        self.start("region", compare=True)

    def start(self, mode="screen", *, compare=False):
        app = self.app
        if self.waiting or (app.busy and not self.voice_request) or not self.allowed():
            app.footer.configure(text="Use local Ollama and finish any pending request before asking about the screen.")
            return
        question = self.voice_request.question if self.voice_request else app.entry.get().strip() or ("What changed?" if compare else vision.DEFAULT)
        try:
            vision.validate_question(question)
        except vision.ScreenError as exc:
            app.footer.configure(text=str(exc))
            return
        if mode not in MODES:
            return
        self.comparing = compare
        self.mode = mode
        self.waiting = True
        label,description = MODES[mode]
        if compare:
            description += " Compare the new selection with the earlier text explanation."
        if self.voice_request:
            description += " The answer and spoken follow-ups will be read aloud. Anyone nearby may hear."
        if not messagebox.askyesno(label+" · One-time preview",
                description + "\n\nThe foreground app and title are checked for sensitive windows. "
                "Hide private content first. Nothing is sent until you choose Analyze once.",
                default="no",parent=app.root):
            self.waiting = False
            return
        if not self.waiting or not self.allowed() or (app.busy and not self.voice_request):
            self.waiting = False
            return
        if compare and (not self.waiting or not app.discussion or monotonic() >= app.discussion["expires"]):
            self.waiting = False
            return
        if not compare:
            app.end_follow()
        app.busy = True
        app.phase = "Capturing once"
        app.entry.configure(state="disabled")
        app.session.drafting.set()
        app.root.withdraw()
        self.timer = app.root.after(400,lambda:self.show(question))

    def pick_region(self, question):
        from PIL import Image, ImageTk
        root = self.app.root
        self.app.phase = "Select region"
        top = self.dialog = tk.Toplevel(root,bg="#101923")
        top.title("Select a region · Local preview")
        top.protocol("WM_DELETE_WINDOW",self.cancel)
        top.bind("<Escape>",lambda event:self.cancel())
        with self.source.copy() as scaled:
            scaled.thumbnail((int(top.winfo_screenwidth()*.90),int(top.winfo_screenheight()*.72)),
                             Image.Resampling.LANCZOS)
            photo = ImageTk.PhotoImage(scaled,master=top)
        width,height = photo.width(),photo.height()
        hint = tk.Label(top,text="Drag a rectangle around the content to explain. Esc cancels.",
                        bg="#101923",fg="#eef5fb",font=("Segoe UI",11),anchor="w")
        hint.pack(fill="x",padx=14,pady=10)
        canvas = self.canvas = tk.Canvas(top,width=width,height=height,bd=0,highlightthickness=0,
                                        bg="#101923",cursor="crosshair")
        canvas.pack(padx=12)
        canvas.image = photo
        canvas.create_image(0,0,image=photo,anchor="nw")
        rect = canvas.create_rectangle(0,0,0,0,outline="#69eed4",width=3,state="hidden")
        row = tk.Frame(top,bg="#101923")
        row.pack(fill="x",padx=12,pady=10)
        confirm = tk.Button(row,text="Preview selection",state="disabled",command=lambda:self.crop(question),
                            bg="#69eed4",fg="#0d121b",padx=12,pady=7,relief="flat")
        confirm.pack(side="right")
        tk.Button(row,text="Cancel",command=self.cancel,bg="#293949",fg="white",
                  padx=12,pady=7,relief="flat").pack(side="right",padx=8)
        tk.Label(row,text="Local only  ·  60 seconds to select",bg="#101923",fg="#9bb4ca").pack(side="left")
        origin = None
        def begin(event):
            nonlocal origin
            origin = (event.x,event.y)
            self.box = None
            confirm.configure(state="disabled")
            canvas.itemconfigure(rect,state="normal")
            canvas.coords(rect,*origin,*origin)
        def drag(event):
            if origin is not None:
                canvas.coords(rect,*origin,max(0,min(width,event.x)),max(0,min(height,event.y)))
        def end(event):
            nonlocal origin
            if origin is None:
                return
            drag(event)
            try:
                self.box = vision.selection_box(origin,(event.x,event.y),(width,height),self.source.size)
                x,y,right,bottom = self.box
                hint.configure(text=f"{right-x} × {bottom-y} pixels selected. Drag again to change the area.")
                confirm.configure(state="normal")
            except vision.ScreenError as exc:
                hint.configure(text=str(exc))
            origin = None
        canvas.bind("<ButtonPress-1>",begin)
        canvas.bind("<B1-Motion>",drag)
        canvas.bind("<ButtonRelease-1>",end)
        top.grab_set()
        top.focus_set()
        self.selection_end = monotonic()+vision.PREVIEW_SECONDS
        self.timer = root.after(vision.PREVIEW_SECONDS*1000,self.cancel)

    def crop(self, question):
        if not self.waiting or self.source is None or not self.box or self.sent:
            return
        if not self.allowed() or monotonic() >= self.selection_end:
            self.cancel()
            return
        try:
            with self.source.crop(self.box) as selected:
                image = vision.encode_frame(selected)
        except Exception:
            self.cancel("Could not prepare this region. No image sent.")
            return
        self.dismiss()
        self.show(question,image)

    def show(self, question, image_bytes=None):
        self.timer = None
        app = self.app
        if not self.waiting or not self.allowed():
            self.cancel()
            return
        try:
            from PIL import Image, ImageTk
            if self.mode == "region" and image_bytes is None:
                self.source = vision.grab_frame("region")
                self.pick_region(question)
                return
            if image_bytes is None:
                image_bytes = vision.capture(self.mode)
            if self.comparing:
                if not app.discussion or monotonic() >= app.discussion["expires"]:
                    self.cancel("Screen discussion expired. No image sent.")
                    return
                self.preview = vision.Comparison(image_bytes,question,app.discussion)
            else:
                self.preview = vision.Preview(image_bytes,question)
            self.preview.generation = getattr(app, "discussion_generation", 0)
            app.restore()
            app.phase = "Review screen"
            top = self.dialog = tk.Toplevel(app.root,bg="#101923")
            top.title(MODES[self.mode][0]+" · Review before sending to local Ollama")
            top.transient(app.root)
            top.protocol("WM_DELETE_WINDOW",self.cancel)
            top.bind("<Escape>",lambda event:self.cancel())
            with io.BytesIO(self.preview.image) as data, Image.open(data) as image:
                image.thumbnail((min(1160,int(top.winfo_screenwidth()*.82)),
                                 min(640,int(top.winfo_screenheight()*.43))),Image.Resampling.LANCZOS)
                photo = ImageTk.PhotoImage(image,master=top)
            def caption(text,color):
                tk.Label(top,text=text,bg="#101923",fg=color,font=("Segoe UI",10),wraplength=680,
                         justify="left").pack(anchor="w",padx=14,pady=6)
            caption("Check the whole image for private information. Cancel if anything is sensitive.","#ffbf80")
            picture = tk.Label(top,image=photo,bd=0)
            picture.image = photo
            picture.pack(padx=14)
            if self.voice_request:
                caption("Voice on · This answer and follow-ups will be read aloud.","#ffbf80")
            caption(("Compare with earlier explanation · " if self.comparing else "") + question,"#eef5fb")
            caption("One image · Qwen 3.5 4B · No saved screenshot or chat memory · Expires in 60 seconds","#69eed4")
            self.personalize = tk.BooleanVar(master=top, value=False)
            tk.Checkbutton(top, variable=self.personalize,
                           text="Use learning preferences from this notebook once (except Quick answer)",
                           bg="#101923", fg="#eef5fb", selectcolor="#293949",
                           activebackground="#101923", activeforeground="#69eed4",
                           wraplength=570, justify="left").pack(anchor="w", padx=12)
            actions = tk.Frame(top,bg="#101923")
            actions.pack(fill="x",padx=14,pady=(2,12))
            tk.Label(actions,text="Help with",bg="#101923",fg="#eef5fb",
                     font=("Segoe UI",10)).pack(side="left",padx=(0,8))
            self.help_choice = ttk.Combobox(actions,values=screen_help.CHOICES,state="readonly",
                                            width=15,font=("Segoe UI",10))
            self.help_choice.set(screen_help.AUTO)
            self.help_choice.pack(side="left")
            if self.comparing:
                self.help_choice.configure(values=("Compare",))
                self.help_choice.set("Compare")
                self.help_choice.configure(state="disabled")
            tk.Button(actions,text="Analyze once",command=self.approve,bg="#69eed4",fg="#0d121b",
                      relief="flat",padx=14,pady=8).pack(side="right")
            cancel = tk.Button(actions,text="Cancel",command=self.cancel,bg="#293949",fg="white",
                               relief="flat",padx=14,pady=8)
            cancel.pack(side="right",padx=8)
            top.grab_set()
            cancel.focus_set()
            self.timer = app.root.after(vision.PREVIEW_SECONDS*1000,self.cancel)
        except vision.ScreenError as exc:
            self.cancel(str(exc))
        except Exception:
            self.cancel("Screen preview unavailable. Check Pillow and the foreground window. No image sent.")

    def dismiss(self):
        if self.source is not None:
            self.source.close()
            self.source = None
        self.box = self.canvas = None
        if self.timer is not None:
            self.app.root.after_cancel(self.timer)
            self.timer = None
        if self.dialog is not None:
            self.dialog.destroy()
            self.dialog = None
        self.help_choice = None
        self.personalize = None

    def approve(self):
        if self.sent:
            return
        if (not self.allowed() or not self.preview or self.help_choice is None
                or not self.preview.approve(screen_help.AUTO if self.comparing else self.help_choice.get(),
                    scope=self.app.data.get("scope") if self.personalize and self.personalize.get() else None)):
            self.cancel()
            return
        self.dismiss()
        app = self.app
        if self.voice_request:
            if not self.voice_request.resolve(self.preview):
                self.cancel()
                return
            self.sent = True
            app.phase = "Analyzing screen"
            app.footer.configure(text="Local screen analysis in progress. Interrupt cancels.")
            return
        app.busy = False
        if not app.submit(("screen",self.preview)):
            self.cancel()
            return
        self.sent = True
        app.phase = "Analyzing screen"
        app.footer.configure(text="Local screen analysis in progress. Press Esc or Interrupt to cancel.")
        app.say("You",self.preview.question)
        app.draft.set("")
        app.session.drafting.set()

    def cancel(self, message="Screen preview cancelled. No image sent."):
        if not self.waiting:
            return
        if self.preview:
            self.preview.discard()
        if self.sent:
            self.app.footer.configure(text="Stopping local screen analysis…")
            return
        self.dismiss()
        self.app.restore()
        if not self.voice_request:
            self.app.busy = False
            self.app.phase = "Ready"
            self.app.entry.configure(state="normal")
        self.app.footer.configure(text=message)
        self.finish()

    def finish(self):
        if self.voice_request:
            self.voice_request.resolve()
            self.voice_request = None
        self.preview = None
        self.comparing = self.sent = self.waiting = False
        if not self.app.draft.get():
            self.app.session.drafting.clear()
