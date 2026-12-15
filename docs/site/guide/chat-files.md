# Files in chat

Ask for the file you want in the conversation where you need it. You can
name a format, ask for the exact original or request an archive. You do
not need a tool command or a path on the server.

| Try asking | What to expect |
| --- | --- |
| “Send me the original spreadsheet I uploaded here.” | The same bytes if the upload is still available to you in this conversation. |
| “Summarize these notes and attach a Markdown file.” | A new text file. Short exports can be created directly in TXT, Markdown, CSV or JSON. |
| “Put the report and the data in a ZIP and attach it.” | A new archive if the agent has a tool that can create it and permission to return it. |

Open the attachment in the assistant's message to preview or download it.
A tool marked **Done** can mean the file was prepared. Check the finished
reply for the file itself.

## When the agent uses private documents

A search or automatic recall can bring a protected document into the reply.
Use a private chat on an authenticated device for exports based on those
documents. Only the person making the request can receive the new file.
Shared chats, external channels and delegated tasks cannot use this export path.

This guide covers the source build with Core `1.2.0b4+rich.7`. Check that
your server supports protected exports before relying on them.

Direct text is limited to 512 KiB of UTF-8 data. Other generated files use
a private temporary directory and can be up to 32 MiB each. The directory expires at the end of the turn.
The attachment in the conversation remains available while its source
documents and the conversation are accessible to you.

## If the file is missing

- **The chat disconnected.** Reopen the same conversation and check the
  last reply and run status. If the agent is still working, wait for it to
  finish. Check any action it may have taken before repeating your request.
- **The answer mentions a file but has no attachment.** If the run has ended,
  ask the agent to attach the existing result in that chat. A name or path
  alone cannot be downloaded. If the temporary output expired before
  publication, ask for a new export.
- **An older file no longer opens.** Check that you still have access to
  the conversation and its sources. A saved download link requires current
  authorization. Ask the owner to restore access if needed.

See [connection recovery](./gateway.md#connection-recovery) for retry rules
and [channel attachments](./channels.md#agent-→-user-attachments) for
delivery through messaging services.
