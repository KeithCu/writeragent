# OCR fuzzing

What happens to a document when OCR gets odd pictures, sends back odd results, dies halfway, or runs while the user keeps working? This was tried once, on December 30, 2026, with throwaway scripts against LibreOffice 26.8. This page says how, so the next run can start from there.

How well an engine reads a page is not under test. A pretend engine takes its place, and all the WriterAgent code around it is real.

Related: [process and network failure fuzzing](failure-fuzzing.md) does the same for the other helpers. [Compute service fuzzing](compute-fuzzing.md) explains `planted(...)`. [Mock sidebar Packet O](mock-llm-sidebar.md#packet-o--vision-ocr) runs OCR from the chat with a pretend answer. The design of OCR is in [image recognition](../images/recognition.md).

## How it works

**A pretend Docling.** A small `docling` package goes into a Python venv through a `.pth` file. The bytes of the "picture" are its orders: `PLAN` and then JSON that says what to do and which name must come back in the text. It can work, be slow, find nothing, raise, run out of memory, crash, hang, get killed, print junk to stdout, or send megabytes. So the real process, pipes, export and css-inline run, and every answer can be matched to its picture.

**Random results.** For the export and the insert, the pretend engine builds a random `DoclingDocument` with the real `docling_core`: headings, nested lists, tables with spans, code, formulas, right-to-left text and odd characters. The words are made up and nearly always unique, so a lost, doubled or misplaced one is easy to find. For PaddleOCR, random answers in the shapes of versions 2 and 3 go through our parser.

**Real LibreOffice.** The results go into Writer documents with 1 to 9 pictures in paragraphs, tables and headers, and into Calc sheets with filled cells around the picture. The document is dumped before, after, and after Undo.

**Real people don't wait.** In some runs something happens while OCR works: typing, deleting or renaming the picture, Undo, switching the sheet or the window, protecting or closing the document. Two documents are open, and OCR starts from the chat tool, the settings dialog or Run Python Script.

## What is checked

- Every word of the result is in the document once, in order, next to its own picture.
- Nothing else in the document changed. In Calc, no filled cell is overwritten and no text becomes a formula.
- One Undo takes one insert back, and the document is as before.
- A result never lands in another document. When the place is gone, there is a clear error.
- Each call ends with a result or a message, Stop works within seconds, no picture is read twice, and the next call works.
- `=PY()` cells still answer while OCR runs, and keep their variables when it is stopped.

Planted mistakes showed whether the checks see anything. In Writer, a lost word was caught in 18 of 28 runs and a broken Undo in nearly all of 24. In the process orders, a request sent twice was caught in 4 of 10, and a stalled process that stays in use in 8 of 13. A Stop that does nothing was caught only once in 8, so that needs a case of its own.

## What was run

| Part | Size |
|---|---|
| Docling documents through the export | 600 |
| PaddleOCR answers through the parser | 3,000 |
| Into Writer, with Undo | about 130 documents, and 264 small tables with many spans |
| Into Calc, with Undo | about 300 sheets |
| Python process: kills, stalls, crashes, Stop, 1 to 3 callers | about 70 orders |
| Compute service with OCR workers, over HTTP | 485 requests |
| User at work during OCR | 171 orders |
| Pictures: 1 pixel, transparent, 1-bit, 16-bit, CMYK, half a file, very wide, cropped, up to 48 MP | about 15 kinds |
| LibreOffice's languages through Docling's language names | 299 |

Writer, the process handling, the compute service's answers and the two-document orders held up. Some of what the rest found, as a record of what this is good for:

- A new major version of a package that the user installs broke every OCR run, while the tests passed on the locked older one.
- OCR and `=PY()` cells shared one process, so cells waited for OCR, and stopping it wiped their variables.
- In Calc the text landed behind the picture and on filled cells.
- A scanned line that starts with `=` became a formula.
- A cropped picture was read whole.
- A large photo grew too big when it was turned into PNG.

The false alarms came from the test side: pictures expected in the wrong order, and an Undo by the pretend user that counted as a lost insert.

## What isn't covered

- **Real engines.** RapidOCR read three pages through our export, and Docling's options were built for every engine choice. A full Docling run needs its layout models. PaddleOCR, EasyOCR, Tesseract, Nemotron and Apple Vision weren't run.
- **Windows and macOS.**
- **A window that freezes.** The wait of a cell behind OCR was measured outside LibreOffice.
- **Draw and Impress**, where OCR only returns text.
- **Tables whose spans overlap.** The engines don't make them, and LibreOffice loses words there.
- **Calc's own reading of numbers.** `00123` becomes 123 and `1/2` a date, as in any pasted table.

## Ideas for later

### Open

- `[eng S few]` Run the user's venv packages in their newest versions once a week (css-inline, Docling, PaddleOCR) and OCR one page. Users get new versions the day they come out, and the locked tests don't notice.
- `[eng M few]` Bring the random inserts into Writer and Calc into the repository as a nightly test.
- `[eng S few]` OCR with a real Docling and its models on a handful of sample pages, by hand before a release.
- `[feature S few]` Paste OCR numbers that Calc would change, such as part numbers with leading zeros, as text.
- `[eng S few]` Run the orders with a user at work on Draw and Impress too, once OCR inserts text there.
