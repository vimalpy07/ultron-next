# Known limits

**Status:** a personal prototype for one user. There is no installer, hosted demo, automatic update or performance benchmark.

**Where it runs:** Windows only. Speech, screen help, the tray, backups and the local-model check all use Windows itself.

**What it cannot do:** browse the web, read email, send messages, open programs, control the mouse or change files. This is on purpose.

**Answers:** they come from small local models and can be wrong or out of date. Tests check the program, not the quality of answers. Speed depends on your computer.

**Local-model check**

- It approves what is already installed. It does not prove that Ollama or a model came from a trusted publisher.
- It cannot protect you from other software running under your own Windows account.
- It understands Ollama's current file layout. A future Ollama version may be refused until the project is updated.

**Privacy**

- Notes and reminders are stored unencrypted in `%LOCALAPPDATA%\ULTRON_NEXT`. Do not save passwords or other secrets.
- Filters try to skip sensitive text and sensitive windows. They can miss some, so hide private content yourself.
- With Gemini turned on, messages in that chat go to Google. Local notes are not included.

**Voice**

- Anyone nearby can speak to it, and replies are read aloud.
- It cannot listen and speak at the same moment.
- Windows' own recognition depends on the language packs you have. Tamil and Tanglish need a Tamil speech pack or a multilingual faster-whisper model.

**Backups** can be opened only by the same Windows account. They do not survive a lost or reset Windows profile.
