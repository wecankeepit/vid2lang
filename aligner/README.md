# vid2lang forced aligner

A Cloud Run **job** that recovers word times for a model's transcript by aligning it to audio we
already hold. Design, costs and the licence trail: [`../docs/ALIGNER.md`](../docs/ALIGNER.md).

```
chunking.py   windows audio under the model's ~40 s ceiling; EMISSIONS are chunked, not alignments
align.py      CTC Viterbi forced alignment over an emission matrix
words.py      token spans -> words, or characters for zh/ja/ko
score.py      the paraphrase check: per-script floors, fraction below the floor
degrade.py    the paraphrase population for calibration, mechanically produced
engine.py     THE ONLY SEAM A TEST CANNOT CROSS: real weights load here
gcs.py        the audio object the transcription ask already uploaded; manifest in, result out
job.py        one execution per video, not per part
deploy/       the job spec, asserted by tests/test_deploy.py
```

**Everything except `engine.py` and `gcs.py` is provable against synthetic inputs**, which is why
the tests are worth their length: an emission matrix is just numbers, so the alignment has a known
right answer.

```bash
cd aligner && PYTHONPATH=src python -B -m pytest -q
```

Use `-B`. A same-length mutation (`-3.0` → `-2.0`) leaves a `.pyc` whose mtime and size still
match after the source is restored, so Python keeps running the mutant — this harness reported two
mutations as caught that in fact survived, until the caches were cleared.
