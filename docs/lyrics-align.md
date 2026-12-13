# 在本机生成逐词歌词

`melo lyrics align` 读取已有歌词，用本地 MLX Whisper 推断时间。默认只分析并报告结果。加上 `--apply` 后，通过检查的曲目会在音频旁生成同名 UTF-8 `.ttml`，供支持逐词歌词的 Navidrome 版本读取。

## 准备音频、歌词和模型

- 准备包含 `mlx-whisper` 的 Apple Silicon Python 环境，并让 `ffmpeg` 在 `PATH` 中可用。
- 准备完整的本地 MLX Whisper 模型目录。目录需要 `config.json` 及 `weights.safetensors` 或 `weights.npz`。省略 `--model` 时，命令查找 Hugging Face 本地缓存中的 `mlx-community/whisper-large-v3-turbo`。
- 把 UTF-8 `.lrc` 或 `.txt` 放在音频旁，使用相同文件名。单首也可以用 `--lyrics` 指定源文件。LRC 的多时间标签和 `offset` 会用于定位对应段落。

命令使用本机模型和音频。它不会下载模型或上传音频与歌词。报告只含路径、状态和行数等统计。

## 先检查，再写入

```sh
melo lyrics align "/path/to/track.flac" \
  --python /opt/homebrew/anaconda3/bin/python3 --language zh

melo --json lyrics align "/path/to/album" \
  --python /opt/homebrew/anaconda3/bin/python3 \
  --model "/path/to/local/whisper/model" --apply
```

目录会递归扫描，也可以一次传入多个音频路径。语言默认由模型识别。可用 `--language zh` 或 `--language en` 指定主要语言。

模型先转录音频，用匹配的语音时间找到歌词行，再用歌词文本进行交叉注意力对齐。中文按汉字、英文按词生成时间。弱行保留 LRC 时间。纯文本行如果缺少足够的语音证据，整首会跳过，以保留原文顺序与完整性。

`--min-confidence` 控制模型平均分数，默认 0.45。`--min-coverage` 控制整首歌词中可对齐到逐词的行比例，默认 0.5。已有 TTML 或 ELRC 的音频会跳过。带逐词时间的 LRC 会保留。应用结果不会修改音频和源歌词。

## 使用主唱音轨

如果已分离主唱，用 `--vocals` 传入同一录音、相同时间原点的主唱音轨。生成的 TTML 仍以原音频命名。

```sh
melo lyrics align "/path/to/track.flac" --vocals "/path/to/vocals.wav" \
  --python /opt/homebrew/anaconda3/bin/python3 --apply
```

也可以在模型 Python 环境中准备 Demucs，并把预先下载的权重和模型定义放进本地目录。加 `--separate "/path/to/demucs-models"` 会先分离主唱，默认模型为 `htdemucs`。可用 `--separation-model` 选择目录里的其他模型。主唱音轨存放在临时目录，命令结束时清除。

伴奏、重叠人声、长拖音、录音版本差异和模型识别出的繁简字差异都可能降低覆盖率。
