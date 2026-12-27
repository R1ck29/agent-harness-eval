# wordcount

Counts the words in a text file.

## Usage

```
python app.py notes.txt
```

### Output format

`--format text` (default) prints `notes.txt: 12 words`. Use `--format json` for machine-readable output:

```
python app.py notes.txt --format json
{"path": "notes.txt", "words": 12}
```
