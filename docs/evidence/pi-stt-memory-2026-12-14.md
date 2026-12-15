# Pi STT memory: ORT arena off + malloc_trim (2026-12-14)

The Pi (8 GB) had swap fully used and ~0.9 GB available. `clanka-stt` held
3.0 GB RSS, most of it an ONNX Runtime BFC arena that keeps its high-water
mark for the life of the process.

## Bench

Parakeet TDT 0.6B v2, int8, onnx-asr 0.12.0, onnxruntime 1.32.0, Pi 5. Each
config ran in a fresh process with the service stopped. The clips are Pocket
TTS speech: `short` is 3.1 s, `long` is 100.2 s (the service caps input at
120 s).

| Config | Load | RSS idle | Peak (100 s clip) | RSS after | short | long |
| --- | --- | --- | --- | --- | --- | --- |
| 3 threads, arena on (old) | 9.6 s | 957 MB | 1837 MB | 1831 MB | 0.45 s | 25.5 s |
| 3 threads, arena off | 2.9 s | 893 MB | 1687 MB | 922 MB | 0.56 s | 28.3 s |
| 3 threads, arena off + malloc_trim | 2.9 s | 722 MB | 1509 MB | 733 MB | 0.49–0.60 s | 28.1 s |
| 2 threads, arena off + malloc_trim | 2.6 s | 721 MB | 1502 MB | 732 MB | 0.45–0.56 s | 29.1 s |

All configs produced the same transcripts. The 3 GB seen live came from the
arena ratcheting up across requests.

## Live result (service, after deploy)

`enable_cpu_mem_arena = False` plus `malloc_trim(0)` after each request, 3
threads: RSS is 0.76 GB at idle and after a 100 s clip, with a 1.66 GB peak
during that clip. Short-clip latency is 0.6 s. `MemoryMax=1800M` stays above
the peak.

## Host swap (2026-12-14)

The Pi had only the 512 MB `dphys-swapfile`, which stayed full. Added a
1 GiB zstd zram swap via `zram-tools` (`/etc/default/zramswap`: `ALGO=zstd`,
`SIZE=1024`, `PRIORITY=100`) so compressed RAM is used before the SD-card file
(priority -2). `/etc/sysctl.d/90-zram.conf` sets `vm.swappiness=100` and
`vm.page-cluster=0`, the usual tuning for zram-backed swap.
