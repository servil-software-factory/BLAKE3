"""Render only the independently reproducible 0.19.0 RC feature measurements."""
from pathlib import Path
from html import escape
from statistics import median, mean, geometric_mean
import csv, hashlib

witnesses={}
def rates(d,k):
    runs=[]
    for side in ('old','new'):
        times=[]
        for seed in range(1,17):
            stem=d/f'{seed}-{side}'
            assert stem.with_suffix('.load').read_text().startswith('quiet:')
            with stem.with_suffix('.tsv').open() as fp:
                batches=[r for r in csv.reader(fp,delimiter='\t') if r[0]==k]
            assert len(batches)==22
            for row in batches:
                assert len(row)==7 and int(row[2])>0 and int(row[3])>0
                assert row[6]==witnesses.setdefault(k,row[6])
            times.append(sum(int(r[3]) for r in batches)/sum(int(r[2]) for r in batches))
        runs.append(times)
    size=4096 if k=='xof4k' else 65536
    return [median(size/t for t in group) for group in runs],runs

here = Path(__file__).resolve().parent
root = here.parent/'results'
old = '10bd9188cd6a20e6f04e93af4dab902df51db476'
new = '5cc7add08829196f0e1d7181c1e351d8204127aa'
bench = '123c21f2a647290e2a1f2bb446743317031aa625'
parts = ['<svg xmlns="http://www.w3.org/2000/svg" width="1280" height="636" viewBox="0 0 1280 636" role="img" aria-labelledby="title desc">',
         '<title id="title">BLAKE3-Servil 0.19.0: reader and extended output throughput</title>',
         '<desc id="desc">Three single-threaded operations on two AMD CPUs. Bars show median GB/s, gray for 0.17.0 and green for 0.19.0. Both reader tests use an in-memory source. XOF fills the next 4 KiB of a continuing output stream.</desc>',
         '<rect width="1280" height="636" fill="#f8fafc"/>',
         '<g font-family="Arial,Helvetica,sans-serif" fill="#132f45">']

def text(x,y,s,size=23,weight=400,fill='#132f45',anchor='start'):
    parts.append(f'<text x="{x}" y="{y}" fill="{fill}" font-size="{size}" font-weight="{weight}" text-anchor="{anchor}">{escape(s)}</text>')

text(42,49,'BLAKE3-Servil 0.19.0',38,700)
text(42,86,'Hashing 64 KiB from memory or generating the next 4 KiB of output • one thread',25)
for x,label,anchor in [(42,'Operation','start'),(525,'0.17.0','end'),(650,'0.19.0','end'),(700,'Median throughput (GB/s)','start'),(1230,'Speedup','end')]:
    text(x,131,label,20,700,'#455f73',anchor)
for host,cpu,top in [('x86-9700x','AMD Ryzen 7 9700X',148),('x86-avx2','AMD EPYC 7443',342)]:
    d = root/host/'features'
    prov=(d/'provenance.txt').read_text()
    assert f'old {old} new {new} clocks {bench}' in prov and cpu in prov
    for f in ('measure.rs','run.sh','compare.rs'):
        assert hashlib.sha256((here/f).read_bytes()).hexdigest()+'  '+f in prov
    parts.append(f'<rect x="32" y="{top}" width="1216" height="40" fill="#e2eaf1" rx="5"/>')
    text(42,top+28,cpu,23,700)
    rows={r['case']:r for r in csv.DictReader((d/'summary.tsv').open(),delimiter='\t')}
    for i,(k,label) in enumerate([('reader64k_none','Reader, no length hint'),('reader64k_hint','Reader, exact length hint'),('xof4k','Extended output (XOF)')]):
        r=rows[k]; y=top+74+46*i
        (a,b),(t0,t1)=rates(d,k)
        assert [round(mean(t)) for t in (t0,t1)]==[int(r['old_ns']),int(r['new_ns'])]
        assert abs(1000*geometric_mean(t1)/geometric_mean(t0)-int(r['new_over_old_permille']))<1
        assert 0<min(a,b)<=max(a,b)<=15
        print(cpu,k,f'{a:.2f} -> {b:.2f} GB/s, {b/a:.2f}x')
        text(42,y,label);text(525,y,f'{a:.2f}',23,400,'#506780','end');text(650,y,f'{b:.2f}',23,700,'#087565','end')
        for v,dy,color in [(a,-21,'#506780'),(b,-6,'#087565')]:
            parts.append(f'<rect x="700" y="{y+dy}" width="{v*26:.2f}" height="11" fill="{color}" rx="2"/>')
        text(1230,y,f'{b/a:.2f}×',24,700,'#132f45','end')
assert witnesses['reader64k_hint']==witnesses['reader64k_none']
text(42,565,'Longer bars mean more bytes per second. Gray: 0.17.0. Green: 0.19.0. Speedup compares the two medians.',20)
text(42,594,'16 alternating pairs per CPU, fresh link layouts, 22 batches per operation per run. No disk I/O.',19)
text(42,620,f'2026-12-12 UTC  •  0.17.0 {old[:12]}  •  0.19.0 {new[:12]}  •  bench-hashes clocks {bench[:12]}',17,400,'#475d72')
parts.append('</g></svg>')
(root/'reader-xof.svg').write_text('\n'.join(parts)+'\n')
