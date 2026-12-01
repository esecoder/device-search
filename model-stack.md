# Every place a model is used

   ┌───────────────────────┬─────────────┬────────────────────────────────┬──────────────────────────┐
   │ Model                 │ Where       │ What it does                   │ Reachable from the app?  │
   ├───────────────────────┼─────────────┼────────────────────────────────┼──────────────────────────┤
   │ **bge-small-en-v1.5** │ `semantic.p │ Embeds **document text →       │ ✅ **but only 4,488 of   │
   │  (ONNX, local)        │ y`          │ 384-dim vector** for meaning   │ 866K docs are embedded** │
   │                       │             │ search                         │                          │
   ├───────────────────────┼─────────────┼────────────────────────────────┼──────────────────────────┤
   │ **SigLIP2** (ONNX,    │ `image_sear │ **Query text → vector**,       │ ✅ 255 pictures match    │
   │ local)                │ ch.py`      │ compared against **embedded    │ "screenshot of code"     │
   │                       │             │ images**                       │                          │
   ├───────────────────────┼─────────────┼────────────────────────────────┼──────────────────────────┤
   │ **Whisper tiny**      │ `audio.py`  │ **Transcribes audio → text**,  │ ✅ 44 audio files, **0   │
   │ (local)               │             │ at index time                  │ transcribed**            │
   ├───────────────────────┼─────────────┼────────────────────────────────┼──────────────────────────┤
   │ **jina-reranker-v1-ti │ `rerank.py` │ **Reorders the top results**   │ ✅ the **"re-rank"**     │
   │ ny** (local           │             │ for a query                    │ button                   │
   │ cross-encoder)        │             │                                │                          │
   ├───────────────────────┼─────────────┼────────────────────────────────┼──────────────────────────┤
   │ **Cloud LLM**         │ `answer.py` │ **Synthesises a cited          │ ✅ every question        │
   │ (DeepSeek/OpenAI/Anth │  → `llm.py` │ answer** from snippets         │                          │
   │ ropic)                │             │                                │                          │
   ├───────────────────────┼─────────────┼────────────────────────────────┼──────────────────────────┤
   │ **Cloud LLM as        │ `agent.py   │ Asks the model which           │ 🔴 **unreachable —       │
   │ reranker**            │ :: llm_rera │ candidates answer the query    │ nothing sends `llm=1`**  │
   │                       │ nk`         │                                │                          │
   ├───────────────────────┼─────────────┼────────────────────────────────┼──────────────────────────┤
   │ **PaddleOCR**         │ `extract.py │ OCR for scanned PDFs/images    │ ✅ at index time         │
   │                       │ `           │                                │                          │
   └───────────────────────┴─────────────┴────────────────────────────────┴──────────────────────────┘