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
│   ├── input_sample.md          # フォーマット A (レガシー) のサンプル
│   └── input_kasen_ja.md        # フォーマット B (推奨・新形式) のサンプル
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
4. **Gemini API の呼び出し** — `google.genai` クライアントで `generate_content_stream` を実行します。`MultiSpeakerVoiceConfig` に Speaker 1 / Speaker 2 の `PrebuiltVoiceConfig` を設定し、`response_modalities=["audio"]` で音声を要求します。あわせて **`temperature` は 1.0 固定** (低い値ではサンプリングが収束せず 504 が頻発するため変更不可)、**`seed` は固定値 (デフォルト 42)** を渡し、プロンプト先頭には「全バッチで同じ声で読み上げよ」という短いディレクティブを自動で挿入します。**504 / 503 / 500 / 502 / 429** などの一過性エラーは指数バックオフ (5s / 10s / 20s) で最大 3 回まで自動再試行します。
5. **音声データの組み立て** — ストリーミングで返ってくる音声チャンクをすべて連結します。MIME 型から拡張子が判定できない場合は、PCM データに WAV ヘッダーを付与して WAV 化します。
6. **保存** — `_output/<入力ファイルのボディ名>.wav` に書き出します。同名ファイルが存在する場合は上書きせず、`_1`, `_2`, … と追番を付けて保存します。

### 進捗表示

実行中は次の 5 ステップに分けて進捗を表示します。`[3/5]` の TTS 処理中はスピナーがアニメーションします。

```
[1/5] 入力データの読み込みが完了しました: input_kasen_ja.md
      model=gemini-3.1-flash-tts-preview
      speaker 'Kasumi' → voice=Zephyr
      speaker 'Taro' → voice=Puck
      consistency: temperature=1.0 (fixed), seed=42
[2/5] Gemini TTS APIを呼び出しました
⠹ [3/5] TTS処理中          ← 処理中はスピナーがアニメーション
[4/5] APIからのデータ受信が正常に完了しました (12 chunks / 384,044 bytes)
[5/5] WAVファイルの作成が正常に完了しました: _output/input_kasen_ja.wav
```

一過性のサーバエラーが発生した場合は、自動でリトライが走ります。

```
[3/5] TTS処理中 (応答待ち)...
      chunk 1: audio=960,000 bytes
      ! APIエラー (code=504) — 5秒後に再試行します (試行 1/4)
      chunk 1: audio=960,000 bytes
      chunk 2: audio=960,000 bytes
      ...
```

### バッチ間で声質・音質を一定に保つ仕組み

異なるバッチ (= 別々の入力ファイルや別タイミングの実行) でも同じプロジェクトとして聞こえるようにするため、本スクリプトは次の仕組みを組み合わせています。

1. **`temperature = 1.0` 固定** — Google AI Studio の参考コードと同じ値です。これより低くするとサンプリングが収束せず 504 DEADLINE_EXCEEDED が頻発するため、変更不可としています。
2. **`seed` の固定 (デフォルト 42)** — 同じ入力 + 同じシードなら原則として同じ音声が再生されます。バッチを分けても揃えれば、声質の連続性を担保しやすくなります。バッチごとに変えたい場合は入力ファイルの `# Seed` セクションで指定できます。
3. **プロンプト先頭の `# Production Continuity` ディレクティブ** — 「全バッチが 1 つの収録の続きである」と明示し、声色・音響条件を維持するよう促します。プロンプトの肥大化を避けるため意図的に短い文面にしてあります。

スピーカー (`voice_name`) や `# Model` は入力ファイルで指定する固定値なので、これらを揃えるのも前提条件です。

### サーバ側エラーの自動リトライ

長尺の TTS 生成中に `504 DEADLINE_EXCEEDED` などの一過性エラーが返ってくることがあります。スクリプトは以下のステータスコードに対して、指数バックオフで自動再試行します。

| ステータス | 意味 | 動作 |
|---|---|---|
| 429 | レート制限 | バックオフ後にリトライ |
| 500 / 502 / 503 / 504 | サーバ側の一時的な問題 | バックオフ後にリトライ |

- **最大再試行回数**: 3 回 (初回 + 3 回 = 合計 4 回まで試行)
- **待機時間**: 5 秒 → 10 秒 → 20 秒 (指数バックオフ)
- **HTTP タイムアウト**: 1 回の API 呼び出しは 600 秒で打ち切り

これらの定数はスクリプト先頭の `HTTP_TIMEOUT_MS` / `MAX_RETRIES` / `RETRY_BASE_DELAY` で調整できます。

## 入力ファイルの記述方法

入力ファイルは Markdown 形式で、`_input/` フォルダ配下に配置します。**2 つのフォーマット**に対応しており、ファイル内容を見て自動判別されます。

### フォーマット B (推奨・新形式): `# AUDIO PROFILE: <name>` ベース

スピーカー名を自由に指定でき、各スピーカーごとに固有のオーディオプロフィール (ボイスタイプ・キャラクター設定・シーン・ディレクターズノート) を書けるのが特徴です。

````markdown
# Model
<TTS モデル名>

# AUDIO PROFILE: <スピーカー名 1>
## Voice Type
<voice_name>

## <キャラクター紹介や役どころなど任意の見出し>
<自由記述...>

## THE SCENE: <シーン名>
<シーン描写...>

# Director's note
Style: ...
Pace: ...
Accent: ...

# AUDIO PROFILE: <スピーカー名 2>
## Voice Type
<voice_name>

...同上...

## Transcript:
<スピーカー名 1>:
<セリフ>
<スピーカー名 2>:
<セリフ>
...
````

ポイント:

- `# AUDIO PROFILE: <name>` の `<name>` がスピーカー識別子になります。**`## Transcript:` 内の `<name>:` プレフィックスと完全一致させてください**。
- 各 `# AUDIO PROFILE` ブロック内の `## Voice Type` 直下の最初の非空行が prebuilt voice 名 (例: `Zephyr`, `Puck`) になります。
- `## Director's note` などのキャラクター固有の指示は各 `# AUDIO PROFILE` ブロック内に書いてください。
- `# THE SCENE: …` / `# SAMPLE CONTEXT` などの H1 ブロックは AUDIO PROFILE の外に置けば **全スピーカー共通の文脈**として扱われ、プロンプトには 1 度だけ登場します。
- スピーカーは **2 名以上**必要です。
- `# Model` 以降のすべての内容 (AUDIO PROFILE / 共通セクション / Transcript) が Gemini API のプロンプトとして渡されます。さらに先頭に **「AUDIO PROFILE は話者ごと、THE SCENE / SAMPLE CONTEXT は全話者共通」** という旨のリーディング指示が自動的に挿入されます。

サンプル: [`_input/input_kasen_ja.md`](_input/input_kasen_ja.md)

### フォーマット A (レガシー): `# Voice Name` + `# Prompt` ベース

`# AUDIO PROFILE:` セクションが無い場合は、自動的にこちらのレガシーパスで解釈されます。スピーカー名は `Speaker 1` / `Speaker 2` 固定です。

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
- **`# Prompt`**: この見出し行より後ろの内容がすべて API に渡されます。台本中の話者は `Speaker 1:` / `Speaker 2:` で示してください。

サンプル: [`_input/input_sample.md`](_input/input_sample.md)

#### 任意のシード指定セクション (バッチ間の声質・音質の安定化)

以下の任意 H1 セクションを (フォーマット A なら `# Prompt` より前、フォーマット B なら任意の位置に) 追加すると Gemini に渡す乱数シードを上書きできます。省略時はスクリプトのデフォルト値 (`seed=42`) が使われ、同一入力からは原則同じ音声が出力されます。

```markdown
# Seed
42
```

- **`# Seed`**: 整数の乱数シード。同じシード + 同じ入力なら原則同じ音声になります。バッチ間で揃えたい場合は同じ値を使ってください。
- **`temperature` は 1.0 で固定** (オーバーライド不可)。`# Temperature` セクションを書いても無視されます。低温度ではサンプリングが収束せず 504 が頻発する事象が確認されたため、固定値での運用に倒しています。

### コードブロックによる注釈

プロンプト本文 (フォーマット A は `# Prompt` 以降、フォーマット B は `# Model` 以降の全文) に書いた ` ``` ` で囲まれたコードブロックは **注釈** として扱われ、TTS には渡されません。台本上のメモ・ト書き・収録メモなどを残したい場合に活用できます。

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
- **フォーマット**: Gemini TTS API がネイティブに返す **24 kHz / 16-bit / モノラル** の PCM (`audio/L16;rate=24000`) をそのまま WAV ヘッダーで包んで保存します。リサンプリングやビット深度の変換は行いません

> **補足**: Gemini TTS API は仕様上 24 kHz / 16-bit / モノラル固定で音声を返します。`SpeechConfig` にサンプルレートやビット深度を指定するパラメータは存在しないため、48 kHz / 24-bit といった高解像度出力を API に直接要求することはできません。
