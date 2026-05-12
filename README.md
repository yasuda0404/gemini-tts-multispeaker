# gemini-tts-multispeaker

Gemini の Multi-Speaker TTS を使って、Markdown 形式の指示ファイルからマルチスピーカー音声 (WAV) を生成する CLI スクリプトです。

## ファイル構成

```
gemini-tts-multispeaker/
├── gemini-tts-multispeaker.py   # 本体スクリプト (CLI)
├── ai_studio_code_tts.py        # 参考: Google AI Studio が生成した元コード
├── main.py                      # uv プロジェクトのエントリ (未使用)
├── pyproject.toml               # uv / Python プロジェクト設定
├── uv.lock                      # uv ロックファイル
├── mise.toml                    # mise (ランタイム管理) 設定
├── .python-version              # Python バージョン指定
├── .env                         # GEMINI_API_KEY を記述 (gitignore 対象)
├── README.md                    # 本ファイル
├── _input/                      # 入力 Markdown ファイル置き場
│   └── input_sample.md          # 入力フォーマットのサンプル
└── _output/                     # 生成された WAV の出力先 (自動作成)
```

## セットアップ

依存関係は PEP 723 のインラインスクリプトメタデータとして `gemini-tts-multispeaker.py` の先頭に記述してあるため、`uv run` を使えば自動で解決されます。

1. リポジトリのルートに `.env` を用意し、Gemini API キーを記述します。

   ```
   GEMINI_API_KEY=your-api-key-here
   ```

2. `_input/` フォルダに、後述のフォーマットで Markdown ファイルを置きます。

## 使い方

```bash
uv run gemini-tts-multispeaker.py <入力ファイル名>
```

例:

```bash
uv run gemini-tts-multispeaker.py input_sample.md
```

実行すると `_input/input_sample.md` を読み込み、生成された WAV を `_output/input_sample.wav` として保存します。

## 処理概要

`gemini-tts-multispeaker.py` の処理フローは次の通りです。

1. **環境変数の読み込み** — `python-dotenv` でスクリプトと同階層の `.env` から `GEMINI_API_KEY` を読み込みます。
2. **引数の解析** — `argparse` でコマンドライン引数 (入力ファイル名) を受け取ります。
3. **入力ファイルのパース** — `_input/<入力ファイル名>` を開き、Markdown を解析して以下を取り出します。
   - `# Model` セクションの本文 → TTS モデル名
   - `# Voice Name` (または `# Voice Type`) セクションの `For Speaker 1:` / `For Speaker 2:` 行 → 各スピーカーの voice_name
   - `# Prompt` 行以降ファイル末尾までの本文 → API に渡す `text`
   - **本文中の ` ``` ` で囲まれたフェンス付きコードブロックは注釈とみなして除去し、TTS には渡しません。**
4. **Gemini API の呼び出し** — `google.genai` クライアントで `generate_content_stream` を実行します。`MultiSpeakerVoiceConfig` に Speaker 1 / Speaker 2 の `PrebuiltVoiceConfig` を設定し、`response_modalities=["audio"]` で音声を要求します。
5. **音声データの組み立て** — ストリーミングで返ってくる音声チャンクをすべて連結します。MIME 型から拡張子が判定できない場合は、PCM データに WAV ヘッダーを付与して WAV 化します。
6. **保存** — `_output/<入力ファイルのボディ名>.wav` に書き出します。同名ファイルが存在する場合は上書きせず、`_1`, `_2`, … と追番を付けて保存します。

### 進捗表示

実行中は次の 5 ステップに分けて進捗を表示します。`[3/5]` の TTS 処理中はスピナーがアニメーションします。

```
[1/5] 入力データの読み込みが完了しました: input_sample.md
      model=gemini-3.1-flash-tts-preview, Speaker 1=Fenrir, Speaker 2=Puck
[2/5] Gemini TTS APIを呼び出しました
⠹ [3/5] TTS処理中          ← 処理中はスピナーがアニメーション
[4/5] APIからのデータ受信が正常に完了しました (12 chunks / 384,044 bytes)
[5/5] WAVファイルの作成が正常に完了しました: _output/input_sample.wav
```

## 入力ファイルの記述方法

入力ファイルは Markdown 形式で、`_input/` フォルダ配下に配置します。次の 3 セクションを順に記述してください。

````markdown
# Model
<TTS モデル名>

# Voice Name
For Speaker 1: <Speaker 1 の voice_name>
For Speaker 2: <Speaker 2 の voice_name>

# Prompt
<ここからファイル末尾までの本文がそのまま Gemini API に text として渡されます>
````

- **`# Model`**: 使用する TTS モデル名 (例: `gemini-3.1-flash-tts-preview`) を 1 行で記述します。
- **`# Voice Name`**: 互換のため `# Voice Type` でも認識します。`For Speaker 1: <voice>` / `For Speaker 2: <voice>` の 2 行を記述します (例: `Fenrir`, `Puck`)。
- **`# Prompt`**: この見出し行より後ろの内容がすべて API に渡されます。`# Audio Profile`, `# Director's note`, `## Scene`, `## Transcript` といった指示・台本などを自由に記述できます。台本中の話者は `Speaker 1:` / `Speaker 2:` で示してください。

### コードブロックによる注釈

`# Prompt` 配下 (`## Transcript:` を含む) に書いた ` ``` ` で囲まれたコードブロックは **注釈** として扱われ、TTS には渡されません。台本上のメモ・ト書き・収録メモなどを残したい場合に活用できます。

````markdown
## Transcript:
Speaker 1: [shouting] Halt, traveler!
```
ここは収録ディレクター向けのメモ。
TTS には読み上げられません。
```
Speaker 2: [determination] I carry a message for the elder.
````

サンプル: [`_input/input_sample.md`](_input/input_sample.md)

## 出力ファイル

- **保存先**: スクリプトと同階層の `_output/` フォルダ (存在しなければ自動作成)
- **ファイル名**: 入力ファイルのボディ名 + `.wav` (例: `input_sample.md` → `input_sample.wav`)
- **重複時の挙動**: 同名ファイルが既にある場合は上書きせず、`input_sample_1.wav`, `input_sample_2.wav` … と末尾に追番を付けて保存します
- **フォーマット**: モノラル PCM の WAV。サンプルレートと量子化ビット数は API から返される MIME 型 (例: `audio/L16;rate=24000`) を解析して決定し、必要に応じて WAV ヘッダーを付与します
