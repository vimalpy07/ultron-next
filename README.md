# ULTRON NEXT

A personal AI assistant for Windows that runs its language model on your own computer. It keeps only the notes you choose, and it listens only when you start voice.

A working prototype by [Vimal V](https://vimal-v-site.pages.dev/), built to study local AI. [Read the case study](https://vimal-v-site.pages.dev/projects/ultron-next).

![The Conversation page: a question about APIs and a follow-up, both answered by the local model](docs/images/conversation.png)

## What it does

- **Local chat.** Answers come from [Ollama](https://ollama.com) on the same computer, in English, Tamil or Tanglish.
- **A notebook you control.** Add, search, pin, edit and delete notes. Each project can have its own.
- **Reminders and check-ins.** Reminders are delivered by the app itself. Check-ins are off until you turn them on.
- **Voice, started by hand.** Say "Hey Ultron" after pressing Start voice. Esc stops it.
- **Screen help, one picture at a time.** You see the picture first and approve it, or nothing is sent to the model.
- **Encrypted backups.** Protected by your Windows account.

![The Memory page with four sample notes](docs/images/memory.png)

The pictures show sample data.

## Start it

You need Windows 10 or 11, Python 3.11 or newer, and Ollama with two models (about 10 GB).

```powershell
git clone https://github.com/vimalpy07/ultron-next.git
cd ultron-next
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
ollama pull qwen3.5:9b
ollama pull qwen3.5:4b
powershell -ExecutionPolicy Bypass -File tools\enroll.ps1
.venv\Scripts\python Desktop.pyw
```

`enroll.ps1` records which Ollama program and models the app may use. Without it, local chat refuses to answer. Ollama's cloud feature must be off first. [Full installation guide](docs/INSTALL.md).

To see reminders work without Ollama: `.venv\Scripts\python demo.py`

## How it is built

Python, FastAPI, SQLite and Tkinter. The window talks to a small server on the same computer; that server owns the notes, the reminders and every request to the model.

Before each request to Ollama, the app checks that the program and the model files are the ones you approved, and that Ollama's cloud is off. If any check fails, it refuses. [Architecture](docs/ARCHITECTURE.md).

## Tests

```powershell
.venv\Scripts\python run_tests.py
```

455 tests. They use stand-ins for the model, microphone and screen, and block the network, so they show that the code behaves as designed, not how good the answers are.

## Limits

- Windows only, one user, and still a prototype.
- It cannot browse the web, send messages, open programs or change files.
- Notes are stored unencrypted in your Windows profile. Only backups are encrypted.
- Answers come from a small model and can be wrong.

[All known limits](docs/LIMITATIONS.md)

## Licence

[MIT](LICENSE). Python packages, Ollama and the models are separate downloads with their own licences. The two Qwen models are Apache 2.0.

A personal project, not affiliated with or endorsed by Marvel, Ollama or Qwen.
