ai_studio_code_tts.py を、次の「# 修正指示」従って修正し、gemini-tts-multispeaker.py として保存してください

# 修正指示
+ GeminiのAPIキーはコード内に記述せず、実行時に.envファイルからインポートしてください
+ ttsモデルにわたすパラメータ、テキストはコード内に記述せず、コード実行時に_input/ファルダ下の入力ファイルからインポートし、Gemini APIに適切に渡してください
    + 入力ファイル名は、python実行時の引数として渡してください
        + 例：`` uv run gemini-tts-multispaker.py input_sample.md`` と実行すると、_inputフォルダ下の、'input_sample.md'を読み込む
    + 入力ファイルの内容は、./_input/sample.md を参照してください
        + # Model: ttsモデルの種類
        + # Voice Name:speaker 1 および speaker 2 のvoice_name 
        + # Promptからファイルの末尾までは、contentsパラメータとしてAPIにわたす、'text'
    + 入力ファイル内の、# Transcriptのうち、```〜```で囲んだ部分は、注釈のため、TTSに渡さないでください
    + 実行時に適宜、次の進捗状況を表示してください
        + 入力データの読み込み完了
        + Gemini TTS APIの呼び出し完了
        + TTS処理のの進捗（処理進行中のテキストアニメーション）
        + APIからのデータ受け取り正常完了
        + WAVファイルの作成正常完了
+ 音声WAVデータは、入力ファイルと同じボディ名で、拡張子を'.wav'とし、_outputフォルダ下に保存してください
    + 同一ファイル名のwavファイルが存在する場合は、上書きをせず、ファイルのボディ名に '_1', '_2'... と追番をつけて保存してください
+ 本プロジェクトをgithubのリモートレポジトリにpushするために、適切な.gitignore を記述してください
+ また、ReadMe.md を適切にアップデートしてください
    + ファイル構成
    + コード内の処理概要
    + 入力ファイルの記述方法
    + 出力ファイルの保存先・フォーマット等
+  