# Installing ULTRON NEXT

## What you need

| | |
|---|---|
| Windows | 10 or 11 |
| Python | 3.11 or newer, with Tkinter (included in the python.org installer) |
| Ollama | From [ollama.com](https://ollama.com), running on its normal address, `127.0.0.1:11434` |
| Models | `qwen3.5:9b` for chat (6.6 GB) and `qwen3.5:4b` for screen help (3.3 GB) |

Developed on a laptop with 32 GB of memory and a 4 GB graphics card. The first answer after a break is slow, because the model has to load.

## 1. Get the code

```powershell
git clone https://github.com/vimalpy07/ultron-next.git
cd ultron-next
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
```

## 2. Prepare Ollama

```powershell
ollama pull qwen3.5:9b
ollama pull qwen3.5:4b
```

Turn off Ollama's cloud feature. Put this in `%USERPROFILE%\.ollama\server.json`, then quit Ollama from the tray and start it again:

```json
{"disable_ollama_cloud": true}
```

If the file already has other settings, add this one to them. To check:

```powershell
(Invoke-RestMethod http://127.0.0.1:11434/api/status).cloud.disabled
```

It must say `True`.

## 3. Approve this computer's Ollama

```powershell
powershell -ExecutionPolicy Bypass -File tools\enroll.ps1
```

It shows the program and models it found and asks before saving. The approval is stored in `%LOCALAPPDATA%\ULTRON_NEXT\private`, which only your account and Windows can read.

**After updating Ollama or a model**, run it again with `-Replace`. Until you do, chat refuses to answer. That is intended: it is how the app notices a change.

## 4. Start

```powershell
.venv\Scripts\python Desktop.pyw
```

For a terminal instead of a window: `.venv\Scripts\python start.py`

To be called by your name, put it in a file named `owner.local.txt` in the project folder. Git ignores that file.

## Settings

All optional, as environment variables:

| Name | Use | Default |
|---|---|---|
| `NEXT_OLLAMA_MODEL` | Chat model. It must also be approved: `tools\enroll.ps1 -Models <name> -Replace` | `qwen3.5:9b` |
| `NEXT_OWNER` | Your name | `owner.local.txt`, then "Owner" |
| `NEXT_LANGUAGE` | `auto`, `english`, `tamil`, `tanglish` | `auto` |
| `NEXT_STYLE` | `balanced`, `focused`, `playful` | `balanced` |
| `NEXT_WHISPER_DIR` | Folder of a local faster-whisper model, for dictation. Needs `faster-whisper`, `numpy` and `sounddevice` | Windows speech |
| `NEXT_ALLOW_CLOUD`, `NEXT_GEMINI_KEY`, `NEXT_GEMINI_MODEL` | Google Gemini chat. Messages you send there leave your computer | Off |

Never put a key in a file inside the project.

## If something fails

| What you see | Try |
|---|---|
| "Provider unavailable" | Is Ollama running, is its cloud off, and have you run `enroll.ps1` since the last update? |
| `enroll.ps1` says the model is not installed | `ollama list`, then pull the missing one |
| "Missing Windows speech component" | Add the language's speech pack in Windows Settings, or use `NEXT_WHISPER_DIR` |

## Remove it

Quit from the tray, turn off **Start at sign-in** in Settings first if you used it, and delete the project folder. Your notes and backups are in `%LOCALAPPDATA%\ULTRON_NEXT`.
