import requests, re, time, sys
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed

src = Path(r'C:\Users\ADMIN\Downloads\video-to-srt-61600.srt')
out = Path(r'D:\work\python\VideoAI\output.vi.srt')
raw = src.read_text(encoding='utf-8-sig')
blocks = re.split(r'\r?\n\s*\r?\n', raw.strip())
parsed=[]
for b in blocks:
    lines=b.splitlines()
    if len(lines)>=3 and lines[0].strip().isdigit() and '-->' in lines[1]:
        parsed.append((lines[0], lines[1], '\n'.join(lines[2:])))
if not parsed:
    raise SystemExit('Không nhận diện được cue SRT')

url='https://translate.googleapis.com/translate_a/single'
def translate(item):
    i, text = item
    if not text.strip(): return i, text
    for attempt in range(5):
        try:
            r=requests.get(url, params={'client':'gtx','sl':'zh-CN','tl':'vi','dt':'t','q':text}, timeout=25)
            r.raise_for_status()
            data=r.json()
            translated=''.join(seg[0] for seg in data[0] if seg and seg[0] is not None)
            if not translated.strip(): raise ValueError('empty translation')
            return i, translated
        except Exception:
            if attempt==4: raise
            time.sleep(1.5*(attempt+1))

out.write_text('', encoding='utf-8')
for start in range(0,len(parsed),80):
    batch=parsed[start:start+80]
    results={}
    with ThreadPoolExecutor(max_workers=8) as pool:
        futs=[pool.submit(translate,(start+j,c[2])) for j,c in enumerate(batch)]
        for f in as_completed(futs):
            i,t=f.result(); results[i]=t
    translated_blocks=[]
    for j,(num,timing,_) in enumerate(batch):
        t=results[start+j]
        translated_blocks.append(f'{num}\n{timing}\n{t}')
    chunk='\n\n'.join(translated_blocks)+'\n\n'
    with out.open('a',encoding='utf-8',newline='') as f: f.write(chunk)
    # Check each block's cue count and line structure (index/timing/text present)
    check=chunk.strip().split('\n\n')
    assert len(check)==len(batch), (start,len(check),len(batch))
    for original, translated in zip(batch,check):
        lines=translated.splitlines()
        assert lines[0]==original[0] and lines[1]==original[1] and len(lines)>=3
    print(f'Đã dịch và kiểm tra cue {start+1}-{start+len(batch)} / {len(parsed)}', flush=True)

# Final structural audit
final=out.read_text(encoding='utf-8')
out_blocks=re.split(r'\r?\n\s*\r?\n',final.strip())
assert len(out_blocks)==len(parsed), (len(out_blocks),len(parsed))
for i,(b,orig) in enumerate(zip(out_blocks,parsed),1):
    ls=b.splitlines()
    assert ls[0]==orig[0] and ls[1]==orig[1] and len(ls)>=3, f'Cue mismatch {i}'
print(f'FINAL input_cues={len(parsed)} output_cues={len(out_blocks)} output={out}')
