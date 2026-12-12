#!/usr/bin/env python3
"""
Vast.ai Cost Efficiency Calculator
Ranks available instances by cost per CPU performance (Cinebench R23 Multi-thread score)
Handles single and dual socket detection automatically.

conda run -n vast-manager python vast-manager.py --rentable-only --cpu-arch amd64 --include-unverified --show-all --show-bids
(Without --rentable-only it also ranks offers that cannot be rented right now.)
Data-heavy work: add --egress-gb-per-kcb-hour 0.045 --disk-gb 30, so the ranking counts each host's bandwidth and
storage prices, which vary 30x.
Our SAT solver: rank with --sat --disk-gb 30. It uses measured per-thread speed (sat-factors.tsv, written by the Vast
kit's sat_probe.py), because Cinebench does not predict this solver.

Every run saves the whole fetched market (raw offers, gzipped JSON) as offers-<UTC>.json.gz, about 1.6 MB, so
prices and availability can be compared over time. It goes to VAST_SNAPSHOT_DIR if set; else to the workspace's
external NVMe scratch dir (/Volumes/crucial-p3-nvme/ramsey-scratch.noindex/vast-market-snapshots) when that drive is
mounted; else to ~/.cache/vast-manager/snapshots. --snapshot-dir DIR overrides; --no-snapshot skips it.

Renting, bidding, the safety net and benchmarking: .claude/skills/ramsey-vast-ai/SKILL.md (in the ramsey workspace).

"""

import gzip
import json
import os
import requests
import re
import time
from dataclasses import dataclass
from typing import Optional

# Cinebench R23 Multi-thread scores for common CPUs (per socket)
# Format: regex pattern -> (display_name, core_count, multi_thread_score)
# Reviewed 2026-12-11 against the 2,615 rentable offers on Vast. Names are matched after stripping the (R)/(TM)
# marks, and the most specific pattern wins (see lookup_cinebench_score), so '6226R' beats '6226'. Each chip has ONE
# entry: duplicates used to disagree and only the first could match. Desktop/HEDT scores come from reviews; most
# server scores are estimates (public R23 runs on EPYC/Xeon are rare and noisy), so rank with them, then check the
# real throughput with .claude/skills/ramsey-vast-ai/vast-bench.sh before renting.
CINEBENCH_R23_SCORES = {
    # AMD EPYC Server CPUs (per socket)
    r"EPYC\s*9654": ("AMD EPYC 9654", 96, 129000),
    r"EPYC\s*9634": ("AMD EPYC 9634", 84, 108000),
    r"EPYC\s*9554": ("AMD EPYC 9554", 64, 96000),
    r"EPYC\s*9474F": ("AMD EPYC 9474F", 48, 72000),
    r"EPYC\s*9354": ("AMD EPYC 9354", 32, 52000),
    r"EPYC\s*7773X": ("AMD EPYC 7773X", 64, 75000),
    r"EPYC\s*7763": ("AMD EPYC 7763", 64, 72000),
    r"EPYC\s*7713": ("AMD EPYC 7713", 64, 68000),
    r"EPYC\s*7662": ("AMD EPYC 7662", 64, 58000),
    r"EPYC\s*7642": ("AMD EPYC 7642", 48, 50000),
    r"EPYC\s*7601": ("AMD EPYC 7601", 32, 22000),
    r"EPYC\s*7551": ("AMD EPYC 7551", 32, 18000),
    r"EPYC\s*7542": ("AMD EPYC 7542", 32, 35000),
    r"EPYC\s*7532": ("AMD EPYC 7532", 32, 35000),
    r"EPYC\s*7502": ("AMD EPYC 7502", 32, 33000),
    r"EPYC\s*7452": ("AMD EPYC 7452", 32, 31000),
    r"EPYC\s*7402": ("AMD EPYC 7402", 24, 25500),
    r"EPYC\s*7352": ("AMD EPYC 7352", 24, 24000),
    r"EPYC\s*7313": ("AMD EPYC 7313", 16, 18500),
    r"EPYC\s*7282": ("AMD EPYC 7282", 16, 16500),
    r"EPYC\s*7252": ("AMD EPYC 7252", 8, 9500),
    r"EPYC\s*7262": ("AMD EPYC 7262", 8, 10000),
    r"EPYC\s*7543": ("AMD EPYC 7543", 32, 42000),
    r"EPYC\s*7B13": ("AMD EPYC 7B13", 64, 70000),
    r"EPYC\s*7R13": ("AMD EPYC 7R13", 48, 55000),
    r"EPYC\s*7R32": ("AMD EPYC 7R32", 48, 52000),
    r"EPYC\s*7V12": ("AMD EPYC 7V12", 64, 60000),
    r"EPYC\s*9254": ("AMD EPYC 9254", 24, 35000),
    r"EPYC\s*9255": ("AMD EPYC 9255", 24, 36000),
    r"EPYC\s*9335": ("AMD EPYC 9335", 32, 48000),
    r"EPYC\s*9374F": ("AMD EPYC 9374F", 32, 55000),
    r"EPYC\s*9384X": ("AMD EPYC 9384X", 32, 60000),
    r"EPYC\s*9534": ("AMD EPYC 9534", 64, 85000),
    r"EPYC\s*9124": ("AMD EPYC 9124", 16, 25000),
    r"EPYC\s*9135": ("AMD EPYC 9135", 16, 26000),
    r"EPYC\s*9175F": ("AMD EPYC 9175F", 16, 32000),
    r"EPYC\s*9224": ("AMD EPYC 9224", 24, 38000),
    r"EPYC\s*9334": ("AMD EPYC 9334", 32, 50000),
    r"EPYC\s*9454": ("AMD EPYC 9454", 48, 72000),
    r"EPYC\s*7V13": ("AMD EPYC 7V13", 64, 70000),
    r"EPYC\s*7Y83": ("AMD EPYC 7Y83", 64, 68000),
    r"EPYC\s*8224P?": ("AMD EPYC 8224P", 24, 28000),
    # Turin EPYC 9000-series (high core count)
    r"EPYC\s*9555": ("AMD EPYC 9555", 64, 95000),
    r"EPYC\s*9684X": ("AMD EPYC 9684X", 96, 120000),
    r"EPYC\s*9734": ("AMD EPYC 9734", 112, 140000),
    r"EPYC\s*9754": ("AMD EPYC 9754", 128, 160000),
    r"EPYC\s*9755": ("AMD EPYC 9755", 128, 165000),
    r"EPYC\s*9965": ("AMD EPYC 9965", 192, 220000),
    r"EPYC\s*9B14": ("AMD EPYC 9B14", 96, 115000),
    r"EPYC\s*7552": ("AMD EPYC 7552", 48, 45000),
    r"EPYC\s*7K83": ("AMD EPYC 7K83", 64, 68000),
    r"EPYC\s*9J14": ("AMD EPYC 9J14", 96, 118000),
    r"EPYC\s*9K65": ("AMD EPYC 9K65", 192, 215000),
    r"EPYC\s*9K84": ("AMD EPYC 9K84", 96, 115000),
    r"EPYC\s*9V33X": ("AMD EPYC 9V33X", 96, 125000),
    # Intel Core i3
    r"i3.?12100[F]?": ("Intel Core i3-12100/F", 4, 8500),
    # AMD Ryzen 5 / Athlon
    r"Ryzen\s*5\s*3400G": ("AMD Ryzen 5 3400G", 4, 5000),
    r"Ryzen\s*5\s*3500": ("AMD Ryzen 5 3500", 6, 6500),
    r"Ryzen\s*5\s*5500": ("AMD Ryzen 5 5500", 6, 11000),
    r"Athlon\s*3000G": ("AMD Athlon 3000G", 2, 2000),
    r"EPYC\s*7281": ("AMD EPYC 7281", 16, 12000),
    r"EPYC\s*7302P?": ("AMD EPYC 7302/P", 16, 16000),
    r"EPYC\s*7343": ("AMD EPYC 7343", 16, 20000),
    r"EPYC\s*7413": ("AMD EPYC 7413", 24, 25000),
    r"EPYC\s*7443P?": ("AMD EPYC 7443/P", 24, 30000),
    r"EPYC\s*7453": ("AMD EPYC 7453", 28, 32000),
    r"EPYC\s*7513": ("AMD EPYC 7513", 32, 38000),
    r"EPYC\s*7573X": ("AMD EPYC 7573X", 32, 48000),
    r"EPYC\s*7643": ("AMD EPYC 7643", 48, 55000),
    r"EPYC\s*7F72": ("AMD EPYC 7F72", 24, 28000),
    r"EPYC\s*7F52": ("AMD EPYC 7F52", 16, 20000),
    r"EPYC\s*7301": ("AMD EPYC 7301", 16, 12000),
    r"EPYC\s*7351P?": ("AMD EPYC 7351/P", 16, 14000),
    r"EPYC\s*7371": ("AMD EPYC 7371", 16, 16000),
    r"EPYC\s*7401P?": ("AMD EPYC 7401/P", 24, 17000),
    r"EPYC\s*7501": ("AMD EPYC 7501", 32, 22000),
    r"EPYC\s*7663": ("AMD EPYC 7663", 56, 62000),
    r"EPYC\s*7702P?": ("AMD EPYC 7702/P", 64, 60000),
    r"EPYC\s*7742": ("AMD EPYC 7742", 64, 65000),
    r"EPYC\s*7B12": ("AMD EPYC 7B12", 64, 62000),
    r"EPYC\s*7C13": ("AMD EPYC 7C13", 64, 68000),
    r"EPYC\s*7D12": ("AMD EPYC 7D12", 32, 35000),
    r"EPYC\s*75F3": ("AMD EPYC 75F3", 32, 45000),
    r"EPYC\s*7H12": ("AMD EPYC 7H12", 64, 70000),
    r"EPYC\s*7J13": ("AMD EPYC 7J13", 64, 72000),
    r"EPYC\s*7K62": ("AMD EPYC 7K62", 48, 50000),
    r"EPYC\s*7R12": ("AMD EPYC 7R12", 48, 48000),
    r"EPYC\s*7R43": ("AMD EPYC 7R43", 64, 62000),
    r"EPYC\s*7T83": ("AMD EPYC 7T83", 64, 68000),
    
    # AMD Threadripper 9000-series (latest desktop HEDT)
    r"Threadripper\s*9970X": ("AMD Threadripper 9970X", 32, 65000),
    r"Threadripper\s*9980X": ("AMD Threadripper 9980X", 64, 120000),
    r"Threadripper\s*1900X": ("AMD Threadripper 1900X", 8, 8000),
    r"Threadripper\s*PRO\s*7945WX": ("AMD Threadripper PRO 7945WX", 12, 25000),
    
    # Older Ryzen
    r"Ryzen\s*7\s*1800X": ("AMD Ryzen 7 1800X", 8, 7500),
    r"Ryzen\s*5\s*7500F": ("AMD Ryzen 5 7500F", 6, 14000),
    r"Ryzen\s*5\s*8500G": ("AMD Ryzen 5 8500G", 6, 12000),
    r"Ryzen\s*9\s*7945HX": ("AMD Ryzen 9 7945HX", 16, 35000),
    r"EPYC\s*9R14": ("AMD EPYC 9R14", 96, 115000),
    r"Ryzen\s*3\s*4100": ("AMD Ryzen 3 4100", 4, 5500),
    r"Threadripper\s*7970X": ("AMD Threadripper 7970X", 32, 65500),
    
    # Intel Core Ultra (Arrow Lake)
    r"Ultra\s*5\s*245K": ("Intel Core Ultra 5 245K", 14, 22000),
    r"Ultra\s*7\s*265K": ("Intel Core Ultra 7 265K", 20, 30000),
    r"Ultra\s*9\s*285K": ("Intel Core Ultra 9 285K", 24, 38000),
    
    # Intel Core i3/i5 older gens
    r"i3.?10100[F]?": ("Intel Core i3-10100/F", 4, 6000),
    r"i3.?10105": ("Intel Core i3-10105", 4, 6500),
    r"i5.?10500": ("Intel Core i5-10500", 6, 8500),
    r"i5.?7500": ("Intel Core i5-7500", 4, 4500),
    r"i5.?9400[F]?": ("Intel Core i5-9400/F", 6, 7000),
    r"i5.?9600K": ("Intel Core i5-9600K", 6, 7500),
    
    # Intel 11th/12th/13th Gen Core (handles ™ symbol)
    r"i7.?11700": ("Intel Core i7-11700", 8, 13500),
    r"i5.?12400[F]?": ("Intel Core i5-12400/F", 6, 13000),
    r"i5.?13400[F]?": ("Intel Core i5-13400/F", 10, 19000),
    r"i5.?13500": ("Intel Core i5-13500", 14, 22000),
    
    # Older Intel Core (6th-7th gen and earlier)
    r"i5.?6600": ("Intel Core i5-6600", 4, 4300),
    r"i7.?3770K?": ("Intel Core i7-3770/K", 4, 4000),
    r"i7.?5930K": ("Intel Core i7-5930K", 6, 6500),
    r"i7.?6700K?": ("Intel Core i7-6700/K", 4, 5200),
    r"i7.?7700": ("Intel Core i7-7700", 4, 5500),
    r"Pentium.*G4560": ("Intel Pentium G4560", 2, 2000),
    
    # AMD Ryzen 7 APU / Threadripper
    r"Ryzen\s*7\s*5700G": ("AMD Ryzen 7 5700G", 8, 15000),
    r"Threadripper\s*9960X": ("AMD Threadripper 9960X", 24, 55000),
    r"Threadripper\s*PRO\s*7995WX": ("AMD Threadripper PRO 7995WX", 96, 140000),
    r"Threadripper\s*PRO\s*7985WX": ("AMD Threadripper PRO 7985WX", 64, 115000),
    r"Threadripper\s*PRO\s*7975WX": ("AMD Threadripper PRO 7975WX", 32, 75000),
    r"Threadripper\s*PRO\s*7965WX": ("AMD Threadripper PRO 7965WX", 24, 58000),
    r"Threadripper\s*PRO\s*7955WX": ("AMD Threadripper PRO 7955WX", 16, 37000),
    r"Threadripper\s*PRO\s*5995WX": ("AMD Threadripper PRO 5995WX", 64, 90000),
    r"Threadripper\s*PRO\s*5975WX": ("AMD Threadripper PRO 5975WX", 32, 50000),
    r"Threadripper\s*PRO\s*5965WX": ("AMD Threadripper PRO 5965WX", 24, 38000),
    r"Threadripper\s*PRO\s*5955WX": ("AMD Threadripper PRO 5955WX", 16, 28000),
    r"Threadripper\s*PRO\s*5945WX": ("AMD Threadripper PRO 5945WX", 12, 22000),
    r"Threadripper\s*PRO\s*3995WX": ("AMD Threadripper PRO 3995WX", 64, 65000),
    r"Threadripper\s*PRO\s*3975WX": ("AMD Threadripper PRO 3975WX", 32, 48000),
    r"Threadripper\s*PRO\s*3955WX": ("AMD Threadripper PRO 3955WX", 16, 25000),
    
    # AMD Ryzen Threadripper (non-PRO)
    r"Threadripper\s*3990X": ("AMD Threadripper 3990X", 64, 75000),
    r"Threadripper\s*3970X": ("AMD Threadripper 3970X", 32, 40000),
    r"Threadripper\s*3960X": ("AMD Threadripper 3960X", 24, 32000),
    r"Threadripper\s*2990WX": ("AMD Threadripper 2990WX", 32, 28500),   # est. from R20 (two copies disagreed)
    r"Threadripper\s*2970WX": ("AMD Threadripper 2970WX", 24, 24000),   # est. from R20 (two copies disagreed)
    r"Threadripper\s*2950X": ("AMD Threadripper 2950X", 16, 18500),   # est. from R20 (two copies disagreed)
    r"Threadripper\s*1950X": ("AMD Threadripper 1950X", 16, 16500),   # est. from R20 (two copies disagreed)
    
    # AMD Ryzen 9 (single socket consumer/prosumer)
    r"Ryzen\s*9\s*9950X": ("AMD Ryzen 9 9950X", 16, 42000),
    r"Ryzen\s*9\s*9900X": ("AMD Ryzen 9 9900X", 12, 33000),
    r"Ryzen\s*9\s*7950X3D": ("AMD Ryzen 9 7950X3D", 16, 38500),
    r"Ryzen\s*9\s*7950X": ("AMD Ryzen 9 7950X", 16, 39000),
    r"Ryzen\s*9\s*7900X3D": ("AMD Ryzen 9 7900X3D", 12, 27500),
    r"Ryzen\s*9\s*7900X": ("AMD Ryzen 9 7900X", 12, 29000),
    r"Ryzen\s*9\s*7900": ("AMD Ryzen 9 7900", 12, 26000),
    r"Ryzen\s*9\s*5950X": ("AMD Ryzen 9 5950X", 16, 28000),
    r"Ryzen\s*9\s*5900X": ("AMD Ryzen 9 5900X", 12, 21500),
    r"Ryzen\s*9\s*3950X": ("AMD Ryzen 9 3950X", 16, 23000),
    r"Ryzen\s*9\s*3900X": ("AMD Ryzen 9 3900X", 12, 17000),
    
    # AMD Ryzen 7
    r"Ryzen\s*7\s*9800X3D": ("AMD Ryzen 7 9800X3D", 8, 23500),
    r"Ryzen\s*7\s*9700X": ("AMD Ryzen 7 9700X", 8, 20000),
    r"Ryzen\s*7\s*7800X3D": ("AMD Ryzen 7 7800X3D", 8, 18500),
    r"Ryzen\s*7\s*7700X": ("AMD Ryzen 7 7700X", 8, 19700),
    r"Ryzen\s*7\s*7700": ("AMD Ryzen 7 7700", 8, 17500),
    r"Ryzen\s*7\s*5800X3D": ("AMD Ryzen 7 5800X3D", 8, 15000),
    r"Ryzen\s*7\s*5800X": ("AMD Ryzen 7 5800X", 8, 15200),
    r"Ryzen\s*7\s*5800": ("AMD Ryzen 7 5800", 8, 14500),
    r"Ryzen\s*7\s*5700X": ("AMD Ryzen 7 5700X", 8, 14000),
    r"Ryzen\s*7\s*3800X": ("AMD Ryzen 7 3800X", 8, 12000),
    r"Ryzen\s*7\s*3700X": ("AMD Ryzen 7 3700X", 8, 12000),
    
    # AMD Ryzen 5
    r"Ryzen\s*5\s*9600X": ("AMD Ryzen 5 9600X", 6, 15000),
    r"Ryzen\s*5\s*7600X": ("AMD Ryzen 5 7600X", 6, 15200),
    r"Ryzen\s*5\s*7600": ("AMD Ryzen 5 7600", 6, 14000),
    r"Ryzen\s*5\s*5600X": ("AMD Ryzen 5 5600X", 6, 11500),
    r"Ryzen\s*5\s*5600": ("AMD Ryzen 5 5600", 6, 11000),
    r"Ryzen\s*5\s*3600X": ("AMD Ryzen 5 3600X", 6, 9000),
    r"Ryzen\s*5\s*3600": ("AMD Ryzen 5 3600", 6, 8600),
    
    # Intel Xeon W (Workstation) - typically single socket
    r"Xeon\s*[wW]9-3495X": ("Intel Xeon w9-3495X", 56, 72000),
    r"Xeon\s*[wW]9-3475X": ("Intel Xeon w9-3475X", 36, 55000),
    r"Xeon\s*[wW]7-3465X": ("Intel Xeon w7-3465X", 28, 41000),
    r"Xeon\s*[wW]7-3455": ("Intel Xeon w7-3455", 24, 36000),
    r"Xeon\s*[wW]7-2495X": ("Intel Xeon w7-2495X", 24, 35000),
    r"Xeon\s*[wW]5-3435X": ("Intel Xeon w5-3435X", 16, 26000),
    r"Xeon\s*[wW]-3365": ("Intel Xeon W-3365", 32, 33000),
    r"Xeon\s*[wW]-3345": ("Intel Xeon W-3345", 24, 29000),
    r"Xeon\s*[wW]-3323": ("Intel Xeon W-3323", 12, 16000),
    r"Xeon\s*[wW]-3275": ("Intel Xeon W-3275", 28, 28000),
    r"Xeon\s*[wW]-3265": ("Intel Xeon W-3265", 24, 25000),
    r"Xeon\s*[wW]-3245": ("Intel Xeon W-3245", 16, 19000),
    r"Xeon\s*[wW]-3235": ("Intel Xeon W-3235", 12, 17000),
    r"Xeon\s*[wW]-3223": ("Intel Xeon W-3223", 8, 10000),
    r"Xeon\s*[wW]-2295": ("Intel Xeon W-2295", 18, 16500),
    r"Xeon\s*[wW]-2275": ("Intel Xeon W-2275", 14, 14500),
    r"Xeon\s*[wW]-2265": ("Intel Xeon W-2265", 12, 16000),
    r"Xeon\s*[wW]-2255": ("Intel Xeon W-2255", 10, 12500),
    r"Xeon\s*[wW]-2245": ("Intel Xeon W-2245", 8, 10000),
    r"Xeon\s*[wW]-2235": ("Intel Xeon W-2235", 6, 8000),
    r"Xeon\s*[wW]-2225": ("Intel Xeon W-2225", 4, 6000),
    r"Xeon\s*[wW]-2195": ("Intel Xeon W-2195", 18, 20000),
    r"Xeon\s*[wW]-2175": ("Intel Xeon W-2175", 14, 16000),
    r"Xeon\s*[wW]-2155": ("Intel Xeon W-2155", 10, 10500),
    r"Xeon\s*[wW]-2145": ("Intel Xeon W-2145", 8, 9000),
    r"Xeon\s*[wW]-2135": ("Intel Xeon W-2135", 6, 7000),
    r"Xeon\s*[wW]-2125": ("Intel Xeon W-2125", 4, 5000),
    
    # Intel Xeon Scalable (Gold/Platinum) - commonly dual socket in servers
    r"Xeon\s*Platinum\s*8480\+?": ("Intel Xeon Platinum 8480+", 56, 60000),
    r"Xeon\s*Platinum\s*8470": ("Intel Xeon Platinum 8470", 52, 55000),
    r"Xeon\s*Platinum\s*8380": ("Intel Xeon Platinum 8380", 40, 42000),
    r"Xeon\s*Platinum\s*8370C": ("Intel Xeon Platinum 8370C", 32, 38000),
    r"Xeon\s*Platinum\s*8358": ("Intel Xeon Platinum 8358", 32, 35000),
    r"Xeon\s*Platinum\s*8352[YS]?(?!V)": ("Intel Xeon Platinum 8352", 32, 32000),
    r"Xeon\s*Platinum\s*8280": ("Intel Xeon Platinum 8280", 28, 30000),
    r"Xeon\s*Platinum\s*8275CL": ("Intel Xeon Platinum 8275CL", 24, 28000),
    r"Xeon\s*Platinum\s*8260": ("Intel Xeon Platinum 8260", 24, 25000),
    r"Xeon\s*Platinum\s*8180": ("Intel Xeon Platinum 8180", 28, 24000),
    r"Xeon\s*Platinum\s*8168": ("Intel Xeon Platinum 8168", 24, 22000),
    r"Xeon\s*Platinum\s*8160": ("Intel Xeon Platinum 8160", 24, 19500),
    r"Xeon\s*Platinum\s*8124M": ("Intel Xeon Platinum 8124M", 18, 20000),
    
    r"Xeon\s*Gold\s*6442Y": ("Intel Xeon Gold 6442Y", 24, 33000),
    r"Xeon\s*Gold\s*6430": ("Intel Xeon Gold 6430", 32, 31000),
    r"Xeon\s*Gold\s*6348": ("Intel Xeon Gold 6348", 28, 32000),
    r"Xeon\s*Gold\s*6338": ("Intel Xeon Gold 6338", 32, 28000),
    r"Xeon\s*Gold\s*6330": ("Intel Xeon Gold 6330", 28, 24500),
    r"Xeon\s*Gold\s*6326": ("Intel Xeon Gold 6326", 16, 18000),
    r"Xeon\s*Gold\s*6248(?!R)": ("Intel Xeon Gold 6248", 20, 18500),
    r"Xeon\s*Gold\s*6242": ("Intel Xeon Gold 6242", 16, 16500),
    r"Xeon\s*Gold\s*6240": ("Intel Xeon Gold 6240", 18, 15000),
    r"Xeon\s*Gold\s*6238": ("Intel Xeon Gold 6238", 22, 18000),
    r"Xeon\s*Gold\s*6230": ("Intel Xeon Gold 6230", 20, 14500),
    r"Xeon\s*Gold\s*6226(?!R)": ("Intel Xeon Gold 6226", 12, 12500),
    r"Xeon\s*Gold\s*6154": ("Intel Xeon Gold 6154", 18, 19000),
    r"Xeon\s*Gold\s*6152": ("Intel Xeon Gold 6152", 22, 17000),
    r"Xeon\s*Gold\s*6150": ("Intel Xeon Gold 6150", 18, 17500),
    r"Xeon\s*Gold\s*6148": ("Intel Xeon Gold 6148", 20, 18000),
    r"Xeon\s*Gold\s*6142": ("Intel Xeon Gold 6142", 16, 13000),
    r"Xeon\s*Gold\s*6140": ("Intel Xeon Gold 6140", 18, 15500),
    r"Xeon\s*Gold\s*6138": ("Intel Xeon Gold 6138", 20, 15500),
    r"Xeon\s*Gold\s*6136": ("Intel Xeon Gold 6136", 12, 11500),
    r"Xeon\s*Gold\s*6134": ("Intel Xeon Gold 6134", 8, 9000),
    r"Xeon\s*Gold\s*6132": ("Intel Xeon Gold 6132", 14, 13000),
    r"Xeon\s*Gold\s*6130": ("Intel Xeon Gold 6130", 16, 13000),
    r"Xeon\s*Gold\s*6126": ("Intel Xeon Gold 6126", 12, 8000),
    r"Xeon\s*Gold\s*5220": ("Intel Xeon Gold 5220", 18, 13500),
    r"Xeon\s*Gold\s*5218": ("Intel Xeon Gold 5218", 16, 12500),
    r"Xeon\s*Gold\s*5217": ("Intel Xeon Gold 5217", 8, 8500),
    r"Xeon\s*Gold\s*5215": ("Intel Xeon Gold 5215", 10, 7000),
    
    r"Xeon\s*Silver\s*4316": ("Intel Xeon Silver 4316", 20, 17500),
    r"Xeon\s*Silver\s*4314": ("Intel Xeon Silver 4314", 16, 15000),
    r"Xeon\s*Silver\s*4310": ("Intel Xeon Silver 4310", 12, 12000),
    r"Xeon\s*Silver\s*4216": ("Intel Xeon Silver 4216", 16, 10000),
    r"Xeon\s*Silver\s*4214": ("Intel Xeon Silver 4214", 12, 9000),
    r"Xeon\s*Silver\s*4210": ("Intel Xeon Silver 4210", 10, 7500),
    r"Xeon\s*Silver\s*4116": ("Intel Xeon Silver 4116", 12, 8000),
    r"Xeon\s*Silver\s*4114": ("Intel Xeon Silver 4114", 10, 7000),
    r"Xeon\s*Silver\s*4110": ("Intel Xeon Silver 4110", 8, 5500),
    
    # Intel Xeon E5/E7 (older, commonly dual socket)
    r"Xeon\s*E5-2699[Av]*\s*v?4": ("Intel Xeon E5-2699 v4", 22, 17500),
    r"Xeon\s*E5-2697\s*v?4": ("Intel Xeon E5-2697 v4", 18, 15000),
    r"Xeon\s*E5-2696[Av]*\s*v?4": ("Intel Xeon E5-2696 v4", 22, 17500),
    r"Xeon\s*E5-2695[Av]*\s*v?4": ("Intel Xeon E5-2695 v4", 18, 14000),
    r"Xeon\s*E5-2690[Av]*\s*v?4": ("Intel Xeon E5-2690 v4", 14, 12500),
    r"Xeon\s*E5-2680[Av]*\s*v?4": ("Intel Xeon E5-2680 v4", 14, 12000),
    r"Xeon\s*E5-2678[Av]*\s*v?3": ("Intel Xeon E5-2678 v3", 12, 9500),
    r"Xeon\s*E5-2670[Av]*\s*v?3": ("Intel Xeon E5-2670 v3", 12, 9000),
    r"Xeon\s*E5-2660[Av]*\s*v?4": ("Intel Xeon E5-2660 v4", 14, 10500),
    r"Xeon\s*E5-2650[Av]*\s*v?4": ("Intel Xeon E5-2650 v4", 12, 9000),
    r"Xeon\s*E5-2640[Av]*\s*v?4": ("Intel Xeon E5-2640 v4", 10, 7500),
    r"Xeon\s*E5-2630[Av]*\s*v?4": ("Intel Xeon E5-2630 v4", 10, 6500),
    r"Xeon\s*E5-2620[Av]*\s*v?4": ("Intel Xeon E5-2620 v4", 8, 5500),
    r"E5.?1650.*v2": ("Intel Xeon E5-1650 v2", 6, 5000),
    r"E5.?2609.*v3": ("Intel Xeon E5-2609 v3", 6, 3500),
    r"E5.?2620.*v2": ("Intel Xeon E5-2620 v2", 6, 4000),
    r"E5.?2620.*v3": ("Intel Xeon E5-2620 v3", 6, 4500),
    r"E5.?2650.*v3": ("Intel Xeon E5-2650 v3", 10, 8000),
    r"E5.?2650\s*0": ("Intel Xeon E5-2650", 8, 4500),
    r"E5.?2640\s*0": ("Intel Xeon E5-2640", 6, 3800),
    r"E5.?2658A.*v3": ("Intel Xeon E5-2658A v3", 12, 8500),
    r"E5.?2660.*v3": ("Intel Xeon E5-2660 v3", 10, 8000),
    # Additional Core i5/i7 older
    r"i5.?4460": ("Intel Core i5-4460", 4, 3000),
    r"i7.?10700": ("Intel Core i7-10700", 8, 12500),
    r"i9.?13900F": ("Intel Core i9-13900F", 24, 38000),
    # More Xeon E5 v3/v4
    r"E5.?2667.*v3": ("Intel Xeon E5-2667 v3", 8, 9500),
    r"E5.?2673.*v4": ("Intel Xeon E5-2673 v4", 20, 14000),
    r"E5.?2676.*v3": ("Intel Xeon E5-2676 v3", 12, 10000),
    r"E5.?2680.*v3": ("Intel Xeon E5-2680 v3", 12, 11000),
    r"E5.?2673.*v3": ("Intel Xeon E5-2673 v3", 12, 10500),
    r"E5.?2682.*v4": ("Intel Xeon E5-2682 v4", 16, 12000),
    r"E5.?2683.*v3": ("Intel Xeon E5-2683 v3", 14, 12500),
    r"E5.?2683.*v4": ("Intel Xeon E5-2683 v4", 16, 14000),
    r"E5.?2687W.*v4": ("Intel Xeon E5-2687W v4", 12, 13000),
    r"E5.?2687W\s*0": ("Intel Xeon E5-2687W", 8, 8000),
    r"E5.?2690\s*0": ("Intel Xeon E5-2690", 8, 8500),
    r"E5.?2690.*v3": ("Intel Xeon E5-2690 v3", 12, 11500),
    r"Xeon\s*Phi.*7250": ("Intel Xeon Phi 7250", 136, 18000),   # 68C x 4 threads: 136 keeps the socket inference at 1
    # AMD Threadripper 2000-series
    r"Threadripper\s*2920X": ("AMD Threadripper 2920X", 12, 15000),
    # More Xeon E5
    r"E5.?1660.*v3": ("Intel Xeon E5-1660 v3", 8, 9000),
    r"E5.?2690.*v2": ("Intel Xeon E5-2690 v2", 10, 8000),
    r"E5.?2695.*v2": ("Intel Xeon E5-2695 v2", 12, 9500),
    r"E5.?2695.*v3": ("Intel Xeon E5-2695 v3", 14, 13000),
    r"E5.?2696.*v3": ("Intel Xeon E5-2696 v3", 18, 15500),
    r"E5.?2697.*v2": ("Intel Xeon E5-2697 v2", 12, 10000),
    r"E5.?2697.*v3": ("Intel Xeon E5-2697 v3", 14, 13500),
    r"E5.?2698.*v3": ("Intel Xeon E5-2698 v3", 16, 15000),
    r"E5.?2698.*v4": ("Intel Xeon E5-2698 v4", 20, 17500),
    r"E5.?2699.*v3": ("Intel Xeon E5-2699 v3", 18, 16500),
    # Intel Core i7-8xxx
    r"i7.?8700": ("Intel Core i7-8700", 6, 8700),
    r"i7.?8086K": ("Intel Core i7-8086K", 6, 10000),
    # AMD Ryzen 5
    r"Ryzen\s*5\s*8400F": ("AMD Ryzen 5 8400F", 6, 13500),
    # Xeon Gold 6100-series (1st/2nd Gen Scalable)
    r"Gold\s*6133": ("Intel Xeon Gold 6133", 20, 17500),
    # Xeon E5-4xxx / E7-xxxx
    r"E5.?4667.*v4": ("Intel Xeon E5-4667 v4", 18, 16000),
    r"E7.?4880.*v2": ("Intel Xeon E7-4880 v2", 15, 13000),
    r"E7.?8890.*v4": ("Intel Xeon E7-8890 v4", 24, 22000),
    r"E5.?1620.*v4": ("Intel Xeon E5-1620 v4", 4, 6000),
    # Xeon Gold 62xx series (2nd/3rd Gen Scalable)
    r"Gold\s*6146": ("Intel Xeon Gold 6146", 12, 15000),
    r"Gold\s*6226R": ("Intel Xeon Gold 6226R", 16, 17000),
    r"Gold\s*6244": ("Intel Xeon Gold 6244", 8, 12000),
    r"Gold\s*6248R": ("Intel Xeon Gold 6248R", 24, 25000),
    r"Gold\s*6271C": ("Intel Xeon Gold 6271C", 24, 25000),
    r"Gold\s*6252": ("Intel Xeon Gold 6252", 24, 23000),
    r"Gold\s*6254": ("Intel Xeon Gold 6254", 18, 20500),
    r"Gold\s*6258R": ("Intel Xeon Gold 6258R", 28, 27000),
    r"Gold\s*6262V": ("Intel Xeon Gold 6262V", 24, 22000),
    # Xeon Gold 63xx/64xx (3rd/4th Gen Ice Lake/Sapphire Rapids)
    r"Gold\s*6342": ("Intel Xeon Gold 6342", 24, 29000),
    r"Gold\s*6438M": ("Intel Xeon Gold 6438M", 32, 38000),
    r"Gold\s*6448Y": ("Intel Xeon Gold 6448Y", 32, 40000),
    # AMD Threadripper 1000-series
    r"Threadripper\s*1920X": ("AMD Threadripper 1920X", 12, 15000),
    # Intel Core i5 misc
    r"i5.?7400": ("Intel Core i5-7400", 4, 4200),
    # Xeon Platinum Cloud/Azure/AWS variants
    r"Platinum\s*8272CL?": ("Intel Xeon Platinum 8272CL", 26, 32000),
    r"Platinum\s*8273CL": ("Intel Xeon Platinum 8273CL", 26, 33000),
    r"Platinum\s*8272L": ("Intel Xeon Platinum 8272L", 26, 32000),
    r"Platinum\s*8352V": ("Intel Xeon Platinum 8352V", 36, 33000),
    r"Platinum\s*8368": ("Intel Xeon Platinum 8368", 38, 41000),
    r"Platinum\s*8462Y\+?": ("Intel Xeon Platinum 8462Y+", 32, 45000),
    r"Platinum\s*8468": ("Intel Xeon Platinum 8468", 48, 58000),
    r"Platinum\s*8468V": ("Intel Xeon Platinum 8468V", 48, 55000),
    r"Platinum\s*8469C": ("Intel Xeon Platinum 8469C", 24, 35000),
    r"Platinum\s*8481C": ("Intel Xeon Platinum 8481C", 56, 65000),
    # Xeon Silver (common in Vast.ai)
    # Xeon E5-2680 v2 (older, but still common)
    r"E5.?2680.*v2": ("Intel Xeon E5-2680 v2", 10, 7000),
    # More Xeon W patterns (with ® handling)
    r"W.?2123": ("Intel Xeon W-2123", 4, 5500),
    r"W.?2133": ("Intel Xeon W-2133", 6, 7500),
    r"w7.?3445": ("Intel Xeon w7-3445", 24, 28000),
    r"Silver\s*4214R": ("Intel Xeon Silver 4214R", 12, 9500),
    r"Pentium.*G6400": ("Intel Pentium Gold G6400", 2, 3000),
    # AMD Ryzen 3 / Ryzen 5 APU
    r"Ryzen\s*3\s*1200": ("AMD Ryzen 3 1200", 4, 3500),
    r"Ryzen\s*5\s*2400G": ("AMD Ryzen 5 2400G", 4, 5500),
    # Last remaining Xeons
    # Intel Core i7
    r"i7.?14700F": ("Intel Core i7-14700F", 20, 33000),
    r"i9-14900K[SF]*": ("Intel Core i9-14900KS/KF/K", 24, 41000),
    r"i9-13900K[SF]*": ("Intel Core i9-13900KS/KF/K", 24, 40000),
    r"i9-12900K[SF]*": ("Intel Core i9-12900KS/KF/K", 16, 27000),
    r"i9-11900K[F]*": ("Intel Core i9-11900KF/K", 8, 16000),
    r"i9-10900K[F]*": ("Intel Core i9-10900KF/K", 10, 17500),
    r"i9-10850K": ("Intel Core i9-10850K", 10, 16500),
    r"i9-9900K[SF]*": ("Intel Core i9-9900KS/KF/K", 8, 12500),
    
    # Intel Core i9 (HEDT) - single socket
    r"i9-10980XE": ("Intel Core i9-10980XE", 18, 26000),
    r"i9-10940X": ("Intel Core i9-10940X", 14, 20000),
    r"i9-10920X": ("Intel Core i9-10920X", 12, 18500),
    r"i9-10900X": ("Intel Core i9-10900X", 10, 15500),
    r"i9-9980XE": ("Intel Core i9-9980XE", 18, 23000),
    r"i9-9960X": ("Intel Core i9-9960X", 16, 20000),
    r"i9-9940X": ("Intel Core i9-9940X", 14, 17000),
    r"i9-9920X": ("Intel Core i9-9920X", 12, 15000),
    r"i9-9900X": ("Intel Core i9-9900X", 10, 14000),
    r"i9-7980XE": ("Intel Core i9-7980XE", 18, 22000),
    r"i9-7960X": ("Intel Core i9-7960X", 16, 18500),
    r"i9-7940X": ("Intel Core i9-7940X", 14, 16500),
    r"i9-7920X": ("Intel Core i9-7920X", 12, 15000),
    r"i9-7900X": ("Intel Core i9-7900X", 10, 13000),
    
    # Intel Xeon 5th Gen Scalable (Emerald Rapids / Granite Rapids)
    r"Gold\s*6530": ("Intel Xeon Gold 6530", 32, 38000),
    r"Gold\s*6538Y\+?": ("Intel Xeon Gold 6538Y+", 32, 39000),
    r"Gold\s*6554S": ("Intel Xeon Gold 6554S", 36, 43500),
    r"Platinum\s*8558": ("Intel Xeon Platinum 8558", 48, 58000),
    r"Platinum\s*8570": ("Intel Xeon Platinum 8570", 56, 68000),
    r"Platinum\s*8580": ("Intel Xeon Platinum 8580", 60, 72000),
    r"Platinum\s*8581C": ("Intel Xeon Platinum 8581C", 56, 70000),
    r"6960P": ("Intel Xeon 6960P", 72, 85000),
    r"Pentium.*G5420": ("Intel Pentium Gold G5420", 2, 2500),
    r"i7-14700K[F]*": ("Intel Core i7-14700KF/K", 20, 35000),
    r"i7-13700K[F]*": ("Intel Core i7-13700KF/K", 16, 31000),
    r"i7-12700K[F]*": ("Intel Core i7-12700KF/K", 12, 22000),
    r"i7-11700K[F]*": ("Intel Core i7-11700KF/K", 8, 14500),
    r"i7-10700K[F]*": ("Intel Core i7-10700KF/K", 8, 12500),
    r"i7-9700K[F]*": ("Intel Core i7-9700KF/K", 8, 9500),
    r"i7-8700K": ("Intel Core i7-8700K", 6, 9300),
    r"i7-7820X": ("Intel Core i7-7820X", 8, 10000),
    r"i7-7800X": ("Intel Core i7-7800X", 6, 8000),
    r"i7-6950X": ("Intel Core i7-6950X", 10, 14000),
    r"i7-6900K": ("Intel Core i7-6900K", 8, 12500),
    r"i7-6850K": ("Intel Core i7-6850K", 6, 8500),
    r"i7-6800K": ("Intel Core i7-6800K", 6, 8000),
    
    # Intel Core i5
    r"i5-14600K[F]*": ("Intel Core i5-14600KF/K", 14, 24500),
    r"i5-13600K[F]*": ("Intel Core i5-13600KF/K", 14, 24000),
    r"i5-12600K[F]*": ("Intel Core i5-12600KF/K", 10, 17000),
    r"i5-11600K[F]*": ("Intel Core i5-11600KF/K", 6, 11500),
    r"i5-10600K[F]*": ("Intel Core i5-10600KF/K", 6, 9500),
    r"i5-11400[F]*": ("Intel Core i5-11400F", 6, 10500),
    r"i7-12700\b": ("Intel Core i7-12700", 12, 20000),
    
    # Additional AMD EPYC (newer/cloud variants)
    r"EPYC\s*9655": ("AMD EPYC 9655", 96, 135000),
    r"EPYC\s*9B45": ("AMD EPYC 9B45", 64, 95000),
    r"EPYC\s*9V74": ("AMD EPYC 9V74", 80, 110000),
    r"EPYC\s*9V84": ("AMD EPYC 9V84", 96, 130000),
    
    # Intel Xeon Platinum (5th Gen - Emerald Rapids)
    r"Platinum\s*8568Y\+?": ("Intel Xeon Platinum 8568Y+", 48, 60000),
    r"Platinum\s*8573C": ("Intel Xeon Platinum 8573C", 32, 45000),
    r"Platinum\s*8592\+?": ("Intel Xeon Platinum 8592+", 64, 70000),
    
    # AMD Ryzen (older)
    r"Ryzen\s*5\s*2600": ("AMD Ryzen 5 2600", 6, 6500),
    r"Ryzen\s*5\s*2600X": ("AMD Ryzen 5 2600X", 6, 7000),
    r"Ryzen\s*7\s*2700X": ("AMD Ryzen 7 2700X", 8, 9000),
    r"Ryzen\s*7\s*2700": ("AMD Ryzen 7 2700", 8, 8500),
    
    # AMD Threadripper PRO (additional)
    r"Threadripper\s*PRO\s*3945WX": ("AMD Threadripper PRO 3945WX", 12, 18000),
    
    # Additional missing CPUs discovered from Vast.ai (handles ® and ™ chars)
    r"i5.?10400": ("Intel Core i5-10400F", 6, 9000),
    r"i5.?14500": ("Intel Core i5-14500", 14, 22000),
    r"6767P": ("Intel Xeon 6767P", 64, 68000),
    r"6747P": ("Intel Xeon 6747P", 48, 52000),
    r"E5.?2650.*v2": ("Intel Xeon E5-2650 v2", 8, 5500),
    r"E5.?2686.*v4": ("Intel Xeon E5-2686 v4", 18, 16000),
    r"Gold\s*5115": ("Intel Xeon Gold 5115", 10, 8000),
    r"Platinum\s*8480C": ("Intel Xeon Platinum 8480C", 56, 54000),
    
    # Additional CPUs from Vast.ai discovered 2026-01
    # Intel Core i3 / i5 / i7 / i9 (older)
    r"i3.?9100F?": ("Intel Core i3-9100/F", 4, 3900),
    r"i3.?8100": ("Intel Core i3-8100", 4, 3600),
    r"i3.?6100": ("Intel Core i3-6100", 2, 2400),
    r"i3.?7100": ("Intel Core i3-7100", 2, 2500),
    r"i3.?14100F?": ("Intel Core i3-14100/F", 4, 10000),
    r"i3.?13100F?": ("Intel Core i3-13100/F", 4, 9500),
    r"i5.?6500": ("Intel Core i5-6500", 4, 3100),
    r"i5.?6400": ("Intel Core i5-6400", 4, 2800),
    r"i5.?5600X?": ("Intel Core i5-5600X", 6, 11500),
    r"i5.?8500": ("Intel Core i5-8500", 6, 5600),
    r"i5.?8600K": ("Intel Core i5-8600K", 6, 6800),
    r"i5.?3470": ("Intel Core i5-3470", 4, 2560),
    r"i5.?14400[FT]?": ("Intel Core i5-14400/F/T", 10, 18000),
    r"i7.?11800H": ("Intel Core i7-11800H", 8, 13000),
    r"i7.?4790K?": ("Intel Core i7-4790/K", 4, 4500),
    r"i7.?4930K": ("Intel Core i7-4930K", 6, 6500),
    r"i7.?5820K": ("Intel Core i7-5820K", 6, 5700),
    r"i7.?5960X": ("Intel Core i7-5960X", 8, 8000),
    r"i7.?14700\b": ("Intel Core i7-14700", 20, 33000),
    r"11th Gen.*i9.?11900\b": ("Intel Core i9-11900", 8, 16000),
    r"12th Gen.*i7.?12700F": ("Intel Core i7-12700F", 12, 20000),
    r"13th Gen.*i7.?13700\b": ("Intel Core i7-13700", 16, 30000),
    
    # Intel Celeron / Pentium
    r"Celeron.*G5905": ("Intel Celeron G5905", 2, 1650),
    r"Celeron.*G4930": ("Intel Celeron G4930", 2, 1200),
    r"Celeron.*G5900": ("Intel Celeron G5900", 2, 1300),
    r"Celeron.*3855U": ("Intel Celeron 3855U", 2, 600),
    r"Pentium.*G3220": ("Intel Pentium G3220", 2, 1000),
    r"Pentium.*G4400": ("Intel Pentium G4400", 2, 1200),
    
    # Intel Xeon E3/E5 (additional)
    r"E3.?1231.*v3": ("Intel Xeon E3-1231 v3", 4, 4500),
    r"E3.?1225.*v3": ("Intel Xeon E3-1225 v3", 4, 3500),
    r"E3.?1270.*v5": ("Intel Xeon E3-1270 v5", 4, 6000),
    r"E.?2174G": ("Intel Xeon E-2174G", 4, 6500),
    r"E5.?1630.*v4": ("Intel Xeon E5-1630 v4", 4, 5500),
    r"E5.?1650.*v4": ("Intel Xeon E5-1650 v4", 6, 7000),
    r"E5.?2630.*v2": ("Intel Xeon E5-2630 v2", 6, 4000),
    r"E5.?2643.*v4": ("Intel Xeon E5-2643 v4", 6, 8000),
    r"E5.?2648L.*0": ("Intel Xeon E5-2648L", 8, 5000),
    r"E5.?2666.*v3": ("Intel Xeon E5-2666 v3", 10, 9700),
    r"E5.?2696.*v2": ("Intel Xeon E5-2696 v2", 12, 10000),
    r"X5670": ("Intel Xeon X5670", 6, 3000),
    
    # Intel Xeon Gold/Platinum 4th/5th gen
    r"Gold\s*5118": ("Intel Xeon Gold 5118", 12, 10000),
    r"Gold\s*5220R": ("Intel Xeon Gold 5220R", 24, 20000),
    r"Gold\s*5317": ("Intel Xeon Gold 5317", 12, 14000),
    r"Gold\s*5416S": ("Intel Xeon Gold 5416S", 16, 18000),
    r"Gold\s*5418Y": ("Intel Xeon Gold 5418Y", 24, 23000),
    r"Gold\s*6434": ("Intel Xeon Gold 6434", 8, 12000),
    r"6548Y\+?": ("Intel Xeon Gold 6548Y+", 32, 42000),
    r"Platinum\s*8163": ("Intel Xeon Platinum 8163", 24, 24000),
    r"Platinum\s*8490H": ("Intel Xeon Platinum 8490H", 60, 63000),
    r"Silver\s*4410Y": ("Intel Xeon Silver 4410Y", 12, 14000),
    
    # AMD Ryzen (additional)
    r"Ryzen\s*3\s*3300X": ("AMD Ryzen 3 3300X", 4, 6800),
    r"Ryzen\s*3\s*PRO\s*4350G": ("AMD Ryzen 3 PRO 4350G", 4, 5500),
    r"Ryzen\s*5\s*4500": ("AMD Ryzen 5 4500", 6, 8500),
    r"Ryzen\s*7\s*5700\b": ("AMD Ryzen 7 5700", 8, 14000),
    r"Ryzen\s*7\s*8700F": ("AMD Ryzen 7 8700F", 8, 18000),
    r"Ryzen\s*9\s*5900\b": ("AMD Ryzen 9 5900", 12, 21000),
    r"Ryzen\s*9\s*9955HX": ("AMD Ryzen 9 9955HX", 16, 30000),
    
    # AMD Threadripper PRO 9000 series
    r"Threadripper\s*PRO\s*9955WX": ("AMD Threadripper PRO 9955WX", 16, 42000),
    r"Threadripper\s*PRO\s*9975WX": ("AMD Threadripper PRO 9975WX", 32, 80000),
    r"Threadripper\s*PRO\s*9995WX": ("AMD Threadripper PRO 9995WX", 96, 175000),
    r"Threadripper\s*7960X": ("AMD Threadripper 7960X", 24, 55000),
    
    # AMD EPYC (additional)
    r"EPYC\s*7F32": ("AMD EPYC 7F32", 8, 12500),
    r"EPYC\s*9115": ("AMD EPYC 9115", 16, 25000),
    r"EPYC\s*9455": ("AMD EPYC 9455", 48, 75000),
    r"EPYC\s*4585PX": ("AMD EPYC 4585PX", 16, 25000),
    r"EPYC.?Rome": ("AMD EPYC Rome", 64, 50000),
    
    # Misc
    r"FX.?9590": ("AMD FX-9590", 8, 3500),
    r"Athlon\s*300GE": ("AMD Athlon 300GE", 2, 1500),
    r"Xeon\s*Phi.*7210": ("Intel Xeon Phi 7210", 128, 12000),   # 64C with 4 threads per core: 128 makes the 2-threads-per-core socket inference see 1 socket
    
    # Additional discovered 2026-01 round 2
    r"E5.?2620\s*0": ("Intel Xeon E5-2620", 6, 3500),
    r"E5.?2670.*v2": ("Intel Xeon E5-2670 v2", 10, 6500),
    r"E7.?8880.*v4": ("Intel Xeon E7-8880 v4", 22, 20000),
    r"Gold\s*6122": ("Intel Xeon Gold 6122", 8, 7500),
    r"Threadripper\s*PRO\s*9985WX": ("AMD Threadripper PRO 9985WX", 64, 120000),
    r"E5.?2660.*v2": ("Intel Xeon E5-2660 v2", 10, 7000),
    # Added 2026-12-11: CPUs on Vast with no entry. "est." = scaled from the named sibling by cores and clocks;
    # server R23 runs are rare, so treat every server score as +-15% and measure with vast-bench.sh before renting.
    r"EPYC\s*9745": ("AMD EPYC 9745", 128, 145000),            # est. Zen 5c, from 9755 x clocks
    r"EPYC\s*9575F": ("AMD EPYC 9575F", 64, 106000),           # est. from 9555 x clocks
    r"EPYC\s*9535": ("AMD EPYC 9535", 64, 87000),              # est. from 9555
    r"EPYC\s*9355": ("AMD EPYC 9355", 32, 52000),              # est. from 9335
    r"EPYC\s*9015": ("AMD EPYC 9015", 8, 14000),               # est. from 9115
    r"EPYC\s*7Q83": ("AMD EPYC 7Q83", 64, 68000),              # est. like 7K83 / 7Y83
    r"EPYC\s*7V73X": ("AMD EPYC 7V73X", 64, 75000),            # est. like 7773X (Milan-X)
    r"EPYC\s*73F3": ("AMD EPYC 73F3", 16, 21500),              # est. from 7343
    r"EPYC\s*7272": ("AMD EPYC 7272", 12, 12500),              # est. Zen 2, from 7282
    r"EPYC\s*7232P?": ("AMD EPYC 7232P", 8, 8300),             # est. Zen 2, from 7252
    r"EPYC\s*8434P?": ("AMD EPYC 8434P", 48, 52000),           # est. Zen 4c, from 8224P
    r"Threadripper\s*7980X": ("AMD Threadripper 7980X", 64, 98000),   # STH 97,163; overclocking.com 98,427
    r"Threadripper\s*PRO\s*9965WX": ("AMD Threadripper PRO 9965WX", 24, 57000),   # est. from 9960X
    r"Ryzen\s*9\s*5900XT": ("AMD Ryzen 9 5900XT", 16, 27500),   # est. 16-core 5950X at lower clocks
    r"Xeon\s*6760P": ("Intel Xeon 6760P", 64, 65000),          # est. from 6767P
    r"Xeon\s*6768P": ("Intel Xeon 6768P", 64, 67000),          # est. from 6767P
    r"Xeon\s*6776P": ("Intel Xeon 6776P", 64, 66000),          # est. from 6767P
    r"Xeon\s*6740P": ("Intel Xeon 6740P", 48, 50000),          # est. from 6747P
    r"Xeon\s*6530P": ("Intel Xeon 6530P", 32, 36000),          # est.
    r"Xeon\s*6520P": ("Intel Xeon 6520P", 24, 29000),          # est.
    r"Xeon\s*6515P": ("Intel Xeon 6515P", 16, 19000),          # est.
    r"Platinum\s*8559C": ("Intel Xeon Platinum 8559C", 48, 56000),   # est. from 8558
    r"Platinum\s*8563C": ("Intel Xeon Platinum 8563C", 52, 60000),   # est. from 8558
    r"Gold\s*6542Y": ("Intel Xeon Gold 6542Y", 24, 30000),     # est. from 6548Y+
    r"Gold\s*6526Y": ("Intel Xeon Gold 6526Y", 16, 21000),     # est. from 6548Y+
    r"Platinum\s*8375C": ("Intel Xeon Platinum 8375C", 32, 36000),   # est. from 8370C
    r"Platinum\s*8347C": ("Intel Xeon Platinum 8347C", 36, 34000),   # est. from 8352V
    r"Gold\s*6336Y": ("Intel Xeon Gold 6336Y", 24, 24000),     # est. from 6342
    r"Platinum\s*8268": ("Intel Xeon Platinum 8268", 24, 24500),   # est. from 8260
    r"Gold\s*5218R": ("Intel Xeon Gold 5218R", 20, 16000),     # est. from 5218
    r"Gold\s*5120": ("Intel Xeon Gold 5120", 14, 10500),       # est. from 5118
    r"E5.?2697A\s*v4": ("Intel Xeon E5-2697A v4", 16, 14500),  # est. from 2697 v4
    r"E5.?2667\s*v4": ("Intel Xeon E5-2667 v4", 8, 8100),      # est. from 2667 v3
    r"E5.?2618L\s*v4": ("Intel Xeon E5-2618L v4", 10, 7000),   # est. from 2630 v4
    r"E5.?1650\s*v3": ("Intel Xeon E5-1650 v3", 6, 6200),      # est. from 1650 v4
    r"E5.?1680\s*v3": ("Intel Xeon E5-1680 v3", 8, 7800),      # est. from 1660 v3
    r"E5.?2630\s*v3": ("Intel Xeon E5-2630 v3", 8, 5900),      # est. from 2630 v4
    r"E5.?2670\s*0\b": ("Intel Xeon E5-2670", 8, 6000),        # est. Sandy Bridge, from E5-2690
    r"Xeon\s*W-2223": ("Intel Xeon W-2223", 4, 4500),          # est. from W-2225
    r"Xeon\s*w5-3535X": ("Intel Xeon w5-3535X", 20, 31000),    # est. from w5-3435X
    r"Xeon\s*w7-3545": ("Intel Xeon w7-3545", 24, 37000),      # est. from w7-3455
    r"i9.?14900": ("Intel Core i9-14900", 24, 32000),           # est. non-K, power-limited
    r"i9.?9900": ("Intel Core i9-9900", 8, 11500),              # est. non-K
    r"i9.?9820X": ("Intel Core i9-9820X", 10, 12500),           # est.
    r"i9.?12900H": ("Intel Core i9-12900H", 14, 17500),         # est. mobile
    r"Ultra\s*7\s*270K": ("Intel Core Ultra 7 270K Plus", 24, 40000),   # est. 8P+16E, like the 285K
    r"Ultra\s*7\s*265F": ("Intel Core Ultra 7 265F", 20, 31000),       # est. 65 W 265K
    r"Ultra\s*5\s*225F": ("Intel Core Ultra 5 225F", 10, 18000),       # est.
    r"i5.?9500": ("Intel Core i5-9500", 6, 6200),               # est.
    r"i7.?4771": ("Intel Core i7-4771", 4, 4300),               # est. Haswell
    r"i3.?4130": ("Intel Core i3-4130", 2, 2000),               # est. Haswell
    r"Celeron\s*G3900": ("Intel Celeron G3900", 2, 1300),       # est. Skylake, no SMT
    # Added 2026-12-11 (second pass, over all 5,273 amd64 offers incl. unrentable). All est., scaled from siblings.
    r"EPYC\s*9274F": ("AMD EPYC 9274F", 24, 42000),            # from 9254 x clocks
    r"EPYC\s*9475F": ("AMD EPYC 9475F", 48, 82000),            # from 9455 x clocks
    r"EPYC\s*9T24": ("AMD EPYC 9T24", 96, 115000),             # custom Genoa, like 9B14 / 9R14
    r"EPYC\s*7303": ("AMD EPYC 7303", 16, 16500),              # from 7313
    r"Platinum\s*8164": ("Intel Xeon Platinum 8164", 26, 20500),    # Skylake-SP
    r"Platinum\s*8173M": ("Intel Xeon Platinum 8173M", 28, 22000),  # Skylake-SP
    r"Platinum\s*8259CL": ("Intel Xeon Platinum 8259CL", 24, 22500),   # Cascade Lake (AWS)
    r"Platinum\s*8336C": ("Intel Xeon Platinum 8336C", 32, 33000),  # Ice Lake custom, like 8352
    r"Platinum\s*8562Y": ("Intel Xeon Platinum 8562Y+", 32, 43000),    # Emerald Rapids, like 6548Y+
    r"Gold\s*6438Y": ("Intel Xeon Gold 6438Y+", 32, 36000),    # Sapphire Rapids, like 6438M
    r"Gold\s*6438N": ("Intel Xeon Gold 6438N", 32, 33000),     # Sapphire Rapids
    r"Gold\s*6444Y": ("Intel Xeon Gold 6444Y", 16, 22000),     # Sapphire Rapids
    r"Gold\s*5412U": ("Intel Xeon Gold 5412U", 24, 23000),     # like 5418Y
    r"Gold\s*5415\+?": ("Intel Xeon Gold 5415+", 8, 10000),    # Sapphire Rapids
    r"Silver\s*4514Y": ("Intel Xeon Silver 4514Y", 16, 15000), # Emerald Rapids
    r"Silver\s*4215R": ("Intel Xeon Silver 4215R", 8, 8500),   # Cascade Lake
    r"Silver\s*4108": ("Intel Xeon Silver 4108", 8, 4900),     # Skylake-SP
    r"Gold\s*6128": ("Intel Xeon Gold 6128", 6, 6400),         # Skylake-SP
    r"Gold\s*6234": ("Intel Xeon Gold 6234", 8, 9400),         # Cascade Lake
    r"Xeon\s*6787P": ("Intel Xeon 6787P", 86, 85000),          # Granite Rapids, vs 6960P
    r"Xeon\s*6952P": ("Intel Xeon 6952P", 96, 100000),         # Granite Rapids-AP, vs 6960P
    r"Xeon\s*6745P": ("Intel Xeon 6745P", 32, 40000),          # Granite Rapids
    r"Xeon\s*6730P": ("Intel Xeon 6730P", 32, 36000),          # Granite Rapids
    r"Xeon\s*6724P": ("Intel Xeon 6724P", 16, 22000),          # Granite Rapids
    r"Xeon\s*w9-3595X": ("Intel Xeon w9-3595X", 60, 76000),    # from w9-3495X
    r"Xeon\s*w7-2595X": ("Intel Xeon w7-2595X", 26, 39000),    # from w7-2495X
    r"Xeon\s*w5-3425": ("Intel Xeon w5-3425", 12, 18000),      # from w5-3435X
    r"Xeon\s*w3-2435": ("Intel Xeon w3-2435", 8, 11500),       # Sapphire Rapids-W
    r"Xeon\s*W-2102": ("Intel Xeon W-2102", 4, 2500),          # no turbo, no SMT
    r"E5.?2687W\s*v3": ("Intel Xeon E5-2687W v3", 10, 9400),   # Haswell
    r"E5.?2603\s*v3": ("Intel Xeon E5-2603 v3", 6, 2100),      # Haswell, no turbo, no SMT
    r"E5.?2665\s*0\b": ("Intel Xeon E5-2665", 8, 5600),         # Sandy Bridge
    r"E5.?2630\s*0\b": ("Intel Xeon E5-2630", 6, 3700),         # Sandy Bridge
    r"E5.?4650\s*0\b": ("Intel Xeon E5-4650", 8, 6000),         # Sandy Bridge
    r"E3.?1230\s*v3": ("Intel Xeon E3-1230 v3", 4, 4000),      # Haswell
    r"E3.?1240\s*v6": ("Intel Xeon E3-1240 v6", 4, 4800),      # Kaby Lake
    r"E3.?1275(?!\s*v)": ("Intel Xeon E3-1275", 4, 3600),      # Sandy Bridge
    r"X5660": ("Intel Xeon X5660", 6, 3500),                    # Westmere
    r"i7.?9700": ("Intel Core i7-9700", 8, 9000),               # no SMT
    r"i5.?8400": ("Intel Core i5-8400", 6, 6000),               # no SMT
    r"i9.?12900(?![KHF])": ("Intel Core i9-12900", 16, 23000),  # 65 W
    r"i7.?13700F": ("Intel Core i7-13700F", 16, 29000),
    r"i5.?12500": ("Intel Core i5-12500", 6, 12500),
    r"i7.?12800H": ("Intel Core i7-12800H", 14, 15500),         # mobile
    r"i9.?11900F": ("Intel Core i9-11900F", 8, 14000),
    r"i9.?10900F": ("Intel Core i9-10900F", 10, 14000),
    r"Ultra\s*9\s*285HX": ("Intel Core Ultra 9 285HX", 24, 33000),   # mobile
    r"Ultra\s*9\s*285(?![KH])": ("Intel Core Ultra 9 285", 24, 36000),   # 65 W
    r"Ultra\s*7\s*265(?![KF])": ("Intel Core Ultra 7 265", 20, 30000),   # 65 W
    r"Ultra\s*5\s*250K": ("Intel Core Ultra 5 250K Plus", 18, 29000),   # 6P+12E
    r"Ultra\s*5\s*235": ("Intel Core Ultra 5 235", 14, 21000),
    r"Ultra\s*5\s*225(?!F)": ("Intel Core Ultra 5 225", 10, 18000),
    r"Ryzen\s*5\s*9600(?!X)": ("AMD Ryzen 5 9600", 6, 14500),
    r"Ryzen\s*5\s*7500X3D": ("AMD Ryzen 5 7500X3D", 6, 13500),
    r"Ryzen\s*9\s*PRO\s*7945": ("AMD Ryzen 9 PRO 7945", 12, 26000),
    r"Ryzen\s*AI\s*9\s*HX\s*(PRO\s*)?370": ("AMD Ryzen AI 9 HX 370", 12, 20000),   # mobile
    r"Ryzen\s*[79]\s*(8845HS|8745HS|8945H|7940HS)": ("AMD Ryzen 8845HS-class", 8, 16500),   # mobile
    r"Ryzen\s*5\s*PRO\s*4650G": ("AMD Ryzen 5 PRO 4650G", 6, 9000),
    r"Ryzen\s*5\s*4600GE": ("AMD Ryzen 5 4600GE", 6, 8000),
    r"Ryzen\s*5\s*PRO\s*6650H": ("AMD Ryzen 5 PRO 6650H", 6, 10000),   # mobile
}


# AMD engineering samples appear on Vast as "AMD Eng Sample: 100-000000894-04" or "...: 100-000000425_37/24_N": the
# OPN, a stepping, and sometimes boost/base clocks in 100 MHz. They can be great value. Each OPN maps to the retail
# chip it previews, scored at ES_FACTOR of that chip (Ben, 2026-12-11: "match the non-ES chip and trim ~20%"); ES parts
# usually run lower clocks than retail. Evidence as of 2026-12-11; "inferred" = from Vast's thread count and clock only.
# To add one: take the threads and cpu_ghz from `vastai search offers ... --raw`, or search the OPN on Geekbench /
# OpenBenchmarking / valid.x86.fr. An unmapped OPN stays unscored and is listed under "Unknown CPUs".
# Intel samples show up only as "Genuine" (no model), so they cannot be mapped.
ES_FACTOR = 0.8
AMD_ES_OPN_TO_RETAIL = {
    "100-000000020": "AMD EPYC 7702",   # inferred: Rome-era OPN, _30/20 clocks, 128 threads -> 64C
    "100-000000053": "AMD EPYC 7742",   # the 7742's retail OPN; _32/20 clocks, 256 threads = 2 x 64C
    "100-000000054": "AMD EPYC 7502",   # the 7502's retail OPN; 32C/64T (valid.x86.fr), _32/24 clocks
    "100-000000425": "AMD EPYC 7763",   # 64C/128T Milan (Geekbench, CPU-Z), _37/24 clocks
    "100-000000894": "AMD EPYC 9654",   # inferred: 3.71 GHz, 192 / 384 threads -> 96C Genoa
    "100-000000896": "AMD EPYC 9554",   # inferred: Genoa OPN run, 3.61 GHz, 256 threads -> 2 x 64C
    "100-000000897": "AMD EPYC 9334",   # 32C/64T on an SP5 board, 2.55 GHz base (OpenBenchmarking)
    "100-000001247": "AMD EPYC 9754",   # inferred: 3.25 GHz, 256 threads -> 128C Bergamo
    "100-000001535": "AMD EPYC 9755",   # inferred: 4.06 GHz, 512 threads -> 2 x 128C Turin
}

@dataclass
class VastInstance:
    """Represents a Vast.ai instance offer"""
    id: int
    cpu_name: str
    cpu_cores: int
    cpu_cores_effective: float
    cpu_ghz: float
    dph_total: float  # Dollars per hour (on-demand)
    min_bid: float  # Minimum bid price (interruptible)
    ram_gb: float
    disk_gb: float
    reliability: float
    inet_down: float
    inet_up: float
    
    # Template compatibility fields
    cuda_max_good: float = 0.0
    cpu_arch: str = ""
    rentable: bool = False
    
    # Computed fields
    cinebench_match: Optional[str] = None
    cpu_spec_cores: Optional[int] = None  # Cores per socket from spec
    socket_count: int = 1
    cinebench_score_single: Optional[int] = None  # Score per socket
    cinebench_score_total: Optional[int] = None   # Total score (adjusted for sockets)
    cost_per_cinebench_point: Optional[float] = None
    cost_per_cinebench_point_bid: Optional[float] = None  # Cost efficiency at min_bid price

    # Network and storage (2026-12-11). Hosts price both apart from compute, and bandwidth varies 30x between them,
    # so for data-heavy work they can be most of the bill. Both $/1k CB fields above include hidden_per_hour.
    dph_base: float = 0.0          # on-demand compute only, $/h
    inet_up_cost: float = 0.0      # $/GB the instance uploads (its results coming home)
    inet_down_cost: float = 0.0    # $/GB the instance downloads
    storage_cost: float = 0.0      # $/GB/month, billed while the instance exists, stopped or not
    hidden_per_hour: float = 0.0   # projected network + storage, $/h
    machine_id: int = 0            # Vast's id for the physical machine; stable across listings (2026-12-12)


def _normalize_cpu_name(cpu_name: str) -> str:
    """Vast reports names like 'Xeon\u00ae Gold 6138 ' or 'Core\u2122 i9-14900K'; drop the marks and extra spaces."""
    return re.sub(r"\s+", " ", re.sub(r"[\u00ae\u2122]|\((?:R|TM)\)", "", cpu_name)).strip()


def lookup_cinebench_score(cpu_name: str) -> tuple[Optional[str], Optional[int], Optional[int]]:
    """
    Look up the Cinebench R23 multi-thread score for a given CPU name.
    Returns (matched_name, core_count, score) or (None, None, None) if not found.

    The most specific pattern wins: the match that reaches furthest into the name (so 'Gold 6226R' takes the 6226R
    entry, not the 6226 one, and '5900XT' beats '5900X'), then the longest match, then the earlier entry.
    """
    if not cpu_name:
        return None, None, None

    name = _normalize_cpu_name(cpu_name)
    es = re.search(r"Eng\s*Sample:?\s*(100-\d{9})", name, re.IGNORECASE)
    if es:
        retail = AMD_ES_OPN_TO_RETAIL.get(es.group(1))
        matched, cores, score = lookup_cinebench_score(retail) if retail else (None, None, None)
        if matched is None:
            return None, None, None
        return f"{matched} ES x{ES_FACTOR:g}", cores, int(score * ES_FACTOR)

    best, best_key = None, None
    for pattern, entry in CINEBENCH_R23_SCORES.items():
        m = re.search(pattern, name, re.IGNORECASE)
        if m:
            key = (m.end(), m.end() - m.start())
            if best_key is None or key > best_key:
                best, best_key = entry, key

    return best if best else (None, None, None)


def infer_socket_count(vast_cores: int, spec_cores: int) -> int:
    """
    Infer the number of CPU sockets based on comparing Vast's reported
    core count to the CPU's per-socket core count.
    
    Returns 1, 2, or 4 (common server configurations).
    Uses a tolerance to handle slight variations in core reporting.
    """
    if not spec_cores or spec_cores <= 0:
        return 1
    
    ratio = vast_cores / spec_cores
    
    # Conservative logic assuming SMT (threads) is reported by Vast.ai
    # Ratio ~1.0 -> 1 Socket (No SMT)
    # Ratio ~2.0 -> 1 Socket (SMT) - previously inferred as 2 sockets
    # Ratio ~4.0 -> 2 Sockets (SMT)
    # Ratio ~8.0 -> 4 Sockets (SMT)
    
    if ratio <= 2.8:
        return 1
    elif ratio <= 6.5:
        return 2
    else:
        return 4


FETCH_LIMIT = 20000   # 2026-12-11: 5,000 truncated the market (5,304 offers listed that evening)
EXTERNAL_SNAPSHOT_DIR = "/Volumes/crucial-p3-nvme/ramsey-scratch.noindex/vast-market-snapshots"   # Ben, 2026-12-11


def default_snapshot_dir() -> str:
    """VAST_SNAPSHOT_DIR, else the external NVMe scratch dir when that drive is mounted, else ~/.cache."""
    if os.environ.get("VAST_SNAPSHOT_DIR"):
        return os.environ["VAST_SNAPSHOT_DIR"]
    if os.path.isdir(os.path.dirname(EXTERNAL_SNAPSHOT_DIR)):
        return EXTERNAL_SNAPSHOT_DIR
    return os.path.expanduser("~/.cache/vast-manager/snapshots")


SNAPSHOT_DIR_DEFAULT = default_snapshot_dir()


def save_snapshot(offers: list[dict], directory: str, query: dict) -> Optional[str]:
    """Save every fetched offer, raw, as gzipped JSON with the time and query, so the market can be compared over
    time. Written to a temp file and renamed, so a snapshot is never half-written. Returns the path, or None."""
    try:
        os.makedirs(directory, exist_ok=True)
        utc = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        path = os.path.join(directory, f"offers-{utc}.json.gz")
        with gzip.open(path + ".tmp", "wt") as f:
            json.dump({"utc": utc, "query": query, "count": len(offers), "offers": offers}, f)
        os.replace(path + ".tmp", path)
        return path
    except OSError as e:
        print(f"Warning: market snapshot not saved ({e})")
        return None


def fetch_vast_offers(api_key: Optional[str] = None, limit: int = FETCH_LIMIT, verified: bool = True,
                      allocated_storage: float = 5.0) -> list[dict]:
    """
    Fetch available offers from Vast.ai using POST with query body.
    This is the same approach used by the vastai CLI to get all offers.
    
    :param verified: If True (default), filter for only verified hosts. If False, include all.
    """
    url = "https://console.vast.ai/api/v0/bundles/"
    
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    
    # Query format matching the vastai CLI
    # Note: We're NOT filtering by rentable/rented here to get ALL offers
    query = {
        "external": {"eq": False},
        "order": [["dph_total", "asc"]],
        "type": "ask",
        "limit": limit,
        "allocated_storage": allocated_storage
    }

    if verified:
        query["verified"] = {"eq": True}
    
    try:
        response = requests.post(url, headers=headers, json=query, timeout=60)
        response.raise_for_status()
        data = response.json()
        return data.get("offers", [])
    except requests.exceptions.RequestException as e:
        print(f"Error fetching Vast.ai offers: {e}")
        return []


def process_offers(offers: list[dict], egress_gb_per_kcb_hour: float = 0.0, ingress_gb_per_hour: float = 0.0,
                   disk_gb: float = 8.0) -> list[VastInstance]:
    """Process raw offers into VastInstance objects with Cinebench data and socket detection.

    Costs include the projected network and storage: egress_gb_per_kcb_hour GB uploaded per hour per 1,000 CB of the
    offer (results coming home; scales with the box's size), ingress_gb_per_hour GB downloaded, disk_gb GB stored."""
    instances = []
    
    for offer in offers:
        cpu_name = offer.get("cpu_name", "")
        matched_name, spec_cores, cb_score = lookup_cinebench_score(cpu_name)
        
        vast_cores = offer.get("cpu_cores", 0)
        vast_cores_effective = offer.get("cpu_cores_effective", 0)
        dph = offer.get("dph_total", 0)
        min_bid = offer.get("min_bid", 0)
        
        # Infer socket count
        socket_count = 1
        total_score = cb_score
        
        if spec_cores and cb_score and vast_cores > 0:
            socket_count = infer_socket_count(vast_cores, spec_cores)
            # Calculate full machine score
            machine_total_score = cb_score * socket_count
            
            # Adjust score based on the fraction of the machine allocated to this offer
            # If cpu_cores_effective is provided and less than total cpu_cores, scale down
            if vast_cores_effective > 0 and vast_cores_effective < vast_cores:
                fraction = vast_cores_effective / vast_cores
                total_score = int(machine_total_score * fraction)
            else:
                total_score = machine_total_score

            # A listing with fewer threads than one socket has (server parts run 2 threads per core) is a slice of
            # the chip, typically a cloud VM resold on Vast: credit the threads it has, not the whole socket.
            # (2026-12-11: 99 of ~1,870 server offers were slices credited with a full socket, up to 4x too much.)
            if (re.search(r"EPYC|Xeon", matched_name) and not re.search(r"Xeon 6\d{3}E", matched_name)
                    and vast_cores < 2 * spec_cores):
                threads = vast_cores_effective if 0 < vast_cores_effective < vast_cores else vast_cores
                total_score = int(cb_score * threads / (2 * spec_cores))
        
        # Projected network + storage, $/h (2026-12-11). Upload prices run $0.0013-0.04/GB (capped near $0.10), and in
        # the SAT trial pulling certificates home was ~30% of a box's bill, so the cheapest compute can be a bad deal.
        up, down = offer.get("inet_up_cost") or 0.0, offer.get("inet_down_cost") or 0.0
        storage = offer.get("storage_cost") or 0.0
        net = down * ingress_gb_per_hour + (up * egress_gb_per_kcb_hour * total_score / 1000.0 if total_score else 0.0)
        stor = storage * disk_gb / 730.0
        hidden = net + stor
        base = offer.get("dph_base") or 0.0      # compute only; dph_total also folds in the query's storage
        on_demand = base + hidden if base > 0 else dph + net

        # Calculate cost per Cinebench point (lower is better), network and storage included
        cost_per_cb = None
        cost_per_cb_bid = None
        if total_score and on_demand > 0:
            cost_per_cb = (on_demand / total_score) * 1000  # $/1000 CB points/hr
        if total_score and min_bid > 0:
            cost_per_cb_bid = ((min_bid + hidden) / total_score) * 1000
        
        instance = VastInstance(
            id=offer.get("id", 0),
            cpu_name=cpu_name,
            cpu_cores=vast_cores,
            cpu_cores_effective=offer.get("cpu_cores_effective", 0),
            cpu_ghz=offer.get("cpu_ghz", 0),
            dph_total=dph,
            min_bid=min_bid,
            ram_gb=offer.get("cpu_ram", 0) / 1024 if offer.get("cpu_ram") else 0,
            disk_gb=offer.get("disk_space", 0),
            reliability=offer.get("reliability2", 0),
            inet_down=offer.get("inet_down", 0),
            inet_up=offer.get("inet_up", 0),
            cuda_max_good=offer.get("cuda_max_good", 0),
            cpu_arch=offer.get("cpu_arch", ""),
            rentable=offer.get("rentable", False),
            cinebench_match=matched_name,
            cpu_spec_cores=spec_cores,
            socket_count=socket_count,
            cinebench_score_single=cb_score,
            cinebench_score_total=total_score,
            cost_per_cinebench_point=cost_per_cb,
            cost_per_cinebench_point_bid=cost_per_cb_bid,
            dph_base=base,
            inet_up_cost=up,
            inet_down_cost=down,
            storage_cost=storage,
            hidden_per_hour=hidden,
            machine_id=offer.get("machine_id") or 0
        )
        instances.append(instance)
    
    return instances


def print_results(instances: list[VastInstance], top_n: int = 25, min_reliability: float = 0.9, show_bids: bool = False):
    """Print the most cost-efficient instances, ranked by total cost: compute + projected network + storage."""
    scored = [i for i in instances if i.cost_per_cinebench_point is not None and i.reliability >= min_reliability]
    if show_bids:
        scored = [i for i in scored if i.cost_per_cinebench_point_bid is not None]
        scored.sort(key=lambda x: x.cost_per_cinebench_point_bid)
    else:
        scored.sort(key=lambda x: x.cost_per_cinebench_point)

    print("\n" + "=" * 165)
    price_type = "INTERRUPTIBLE (BID)" if show_bids else "ON-DEMAND"
    print(f"VAST.AI CPU COST EFFICIENCY RANKING - {price_type} (by total $ per Cinebench R23 multi-thread point)")
    print(f"Top {top_n} with reliability >= {min_reliability*100:.0f}%. Total$/hr = compute + projected network + storage; "
          f"Hidden = network + storage as a share of the total; ! = upload >= $0.03/GB (the priciest ~10% of hosts)")
    print("=" * 165)
    comp_hdr = "Bid$/hr" if show_bids else "Comp$/hr"
    print(f"\n{'Rank':<5} {'ID':<9} {'$/1k CB':<9} {'Total$/hr':<10} {comp_hdr:<9} {'Hidden':<7} {'Up$/GB':<9} {'Sockets':<8} "
          f"{'Total CB':<10} {'CPU':<28} {'Cores':<9} {'RAM':<7} {'Rel%':<5}")
    print("-" * 165)
    for i, inst in enumerate(scored[:top_n], 1):
        cpu_display = inst.cinebench_match[:27] if inst.cinebench_match else "Unknown"
        core_str = str(inst.cpu_cores)
        if 0 < inst.cpu_cores_effective < inst.cpu_cores:
            core_str = f"{int(inst.cpu_cores_effective)}/{inst.cpu_cores}"
        per_kcb = inst.cost_per_cinebench_point_bid if show_bids else inst.cost_per_cinebench_point
        total = per_kcb * inst.cinebench_score_total / 1000
        comp = inst.min_bid if show_bids else (inst.dph_base or inst.dph_total)
        hidden = inst.hidden_per_hour / total if total > 0 else 0.0
        flag = "!" if inst.inet_up_cost >= 0.03 else " "
        print(f"{i:<5} {inst.id:<9} ${per_kcb:<8.5f} ${total:<9.3f} ${comp:<8.3f} {hidden:>5.0%}  ${inst.inet_up_cost:<7.4f}{flag} "
              f"{str(inst.socket_count) + 'x':<8} {inst.cinebench_score_total:<10,} {cpu_display:<28} {core_str:<9} "
              f"{inst.ram_gb:>4.0f} GB {inst.reliability*100:>4.0f}%")

    print("\n" + "-" * 165)
    dual_socket = sum(1 for i in scored if i.socket_count >= 2)
    print(f"\nSUMMARY: {len(instances)} offers | {len(scored)} with known CPU | {dual_socket} dual-socket detected")
    unknown = set(i.cpu_name for i in instances if not i.cinebench_score_total and i.cpu_name)
    if unknown:
        print(f"\nUnknown CPUs (top 10):")
        for cpu in sorted(unknown)[:10]:
            print(f"  - {cpu}")


# SAT-solver value (2026-12-11). Cinebench does not predict our SAT solver.
# - Two Zen 5 boxes agreed per thread but differed 2x per Cinebench point.
# - A dual-socket Zen 2 EPYC ran 6x slower per lane than the M4.
# So --sat ranks by measured per-thread speed from sat-factors.tsv, one row per measurement: the Vast kit's
# sat_probe.py, or a validation tree compared by compare_val.py.
#   per_thread = M4 lanes per box lane, with every lane busy
#   box throughput in M4 lanes = lanes x per_thread, where lanes ~ the cgroup quota (96% of the threads on the trial
#   boxes)
SAT_TABLE_DEFAULT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..",
                                                  "single-flip-check", "results", "vast-trial-20261211", "sat-factors.tsv"))
SAT_SEED = [  # used when the table is missing: the 2026-12-11 trial boxes (cpu_name, sockets, per_thread)
    ("AMD Ryzen Threadripper PRO 9995WX 96-Cores", 1, 1.042),
    ("AMD Ryzen 9 9900X 12-Core Processor", 1, 0.855),
    ("AMD EPYC 7B12 64-Core Processor", 2, 0.163),
]
LANES_PER_THREAD = 0.96
SAT_GENERATIONS = [  # (class, pattern on the table's display name); the first match wins
    ("zen5", r"EPYC [49][0-9A-Z]{2}5|Threadripper (PRO )?9[0-9]{3}|Ryzen [0-9]+ (PRO )?9[0-9]{3}"),
    ("zen4", r"EPYC [489][0-9A-Z]{2}4|Threadripper (PRO )?7[0-9]{3}|Ryzen [0-9]+ (PRO )?[78][0-9]{3}"),
    ("zen3", r"EPYC 7[0-9A-Z]{2}3|Threadripper (PRO )?5[0-9]{3}|Ryzen [0-9]+ (PRO )?5[0-9]{3}"),
    ("zen2", r"EPYC 7[0-9A-Z]{2}2|Threadripper (PRO )?3[0-9]{3}|Ryzen [0-9]+ (PRO )?[34][0-9]{3}"),
    ("zen1", r"EPYC 7[0-9A-Z]{2}1|Threadripper [12][0-9]{3}|Ryzen [0-9]+ (PRO )?[12][0-9]{3}"),
    ("intel-ddr5", r"(Gold|Platinum|Silver|Bronze) [0-9][45][0-9]{2}|Xeon 6[0-9]{3}|Xeon w[0-9]-|Core Ultra"),
    ("intel-hybrid", r"Core i[3579]-1[234][0-9]{3}"),
    ("intel-ddr4", r"E[357]-[0-9]{4}|(Gold|Platinum|Silver|Bronze) [0-9][123][0-9]{2}|Xeon W-|Core i[3579]-"),
]


def sat_class(display_name: Optional[str], sockets: int) -> str:
    """CPU generation and memory class plus sockets, e.g. 'zen5-1s', 'zen2-2s', 'intel-ddr4-2s'; '' if unknown."""
    for gen, pat in SAT_GENERATIONS:
        if display_name and re.search(pat, display_name):
            return f"{gen}-{max(1, sockets)}s"
    return ""


# Memory population (2026-12-12). Vast publishes RAM but not the memory layout. Sticks come in fixed sizes, so RAM
# bounds how many channels can be populated. Four whole big hosts measured on 12-11/12 fit one rule: a host runs well
# up to ~24 concurrent solver lanes per populated channel and collapses past it.
# - a dual 9654 with 126 GB (~4 channels at 32 GB a stick) peaked at 53 M4-eq at 96 lanes, then 24 at 192 lanes;
# - a dual 7B12 with 126 GB (~4; memory on few of its 8 NUMA nodes) peaked at 48 at 96 lanes, then 27 at 192;
# - the same 9654 CPU with 503 GB (~16) held 112 at 192 lanes and 110 at 368 (23 lanes per channel);
# - a 9995WX with 251 GB (8) ran 192 at 184 lanes (23 per channel).
# Throughput per channel is NOT constant (7 to 24 M4-eq), so the rule caps lanes, not throughput. The estimate assumes
# 32 GB sticks; a host built from smaller ones has more channels, so LOW-RAM is a risk to check, not a certainty:
# node_check.sh reads the real per-node memory seconds after boot, and a measured machine's own row beats any estimate.
MEM_CHANNELS = [  # (pattern on the CPU table's display name, memory channels per socket); the first match wins
    (r"EPYC 4\d{3}", 2),
    (r"EPYC 8[0-9A-Z]{2}4", 6),
    (r"EPYC 9[0-9A-Z]{2}[45]", 12),
    (r"EPYC 7[0-9A-Z]{2}[123]", 8),
    (r"Threadripper PRO", 8),
    (r"Threadripper", 4),
    (r"Ryzen", 2),
    (r"Xeon Phi", 6),
    (r"Xeon 69[0-9]{2}", 12),            # Xeon 6900P (Granite Rapids-AP)
    (r"Xeon 6[0-9]{3}", 8),
    (r"(Platinum|Gold|Silver|Bronze) [0-9][345][0-9]{2}", 8),
    (r"(Platinum|Gold|Silver|Bronze) [0-9][12][0-9]{2}", 6),
    (r"Xeon W-3[0-9]{3}|Xeon w[579]-3", 8),
    (r"Xeon W-2[0-9]{3}|Xeon w[357]-2", 4),
    (r"E[57]-[0-9]{4}", 4),
    (r"Core", 2),
]
DIMM_GB = 32              # a common server stick; smaller sticks populate more channels, so this estimate is cautious
LANES_PER_CHANNEL = 24    # the knee: the most lanes per populated channel seen running well (collapse came by 48)
BIG_HOST_THREADS = 64     # the memory rule applies to whole hosts with at least this many threads
MACHINE_TABLE_DEFAULT = os.path.join(os.path.dirname(SAT_TABLE_DEFAULT), "machine-scores.tsv")


def mem_channels_per_socket(display_name: Optional[str]) -> Optional[int]:
    """Memory channels per socket for a CPU table display name, or None if the family is unknown."""
    for pat, ch in MEM_CHANNELS:
        if display_name and re.search(pat, display_name):
            return ch
    return None


def mem_knee(display_name: Optional[str], sockets: int, ram_gb: float) -> tuple:
    """(estimated populated channels, the CPU's channels, knee in lanes) of a whole host; None where unknown."""
    ch_sock = mem_channels_per_socket(display_name)
    if not ch_sock:
        return None, None, None
    ch_max = ch_sock * max(1, sockets)
    if not ram_gb or ram_gb <= 0:
        return None, ch_max, None
    est = min(ch_max, max(1, round(ram_gb / DIMM_GB)))
    return est, ch_max, LANES_PER_CHANNEL * est


def load_machine_scores(path: Optional[str]) -> dict:
    """machine_id -> {best_lanes, best_m4eq, starved, curve, measured} from machine-scores.tsv.

    The table lives in the Vast kit next to sat-factors.tsv, a permanent file. Vast's machine_id is stable, so a
    machine measured once is known exactly every time it is listed again."""
    out = {}
    if path and os.path.exists(path):
        col = None
        for line in open(path):
            if line.startswith("#"):
                continue
            f = line.rstrip("\n").split("\t")
            if col is None:
                col = {name: k for k, name in enumerate(f)}
                continue
            try:
                ram = f[col["ram_gb"]] if "ram_gb" in col else "-"
                out[int(f[col["machine_id"]])] = {
                    "best_lanes": int(f[col["best_lanes"]]), "best_m4eq": float(f[col["best_m4eq"]]),
                    "starved": f[col["starved"]], "curve": f[col["curve"]], "measured": f[col["measured_utc"]],
                    "ram_gb": float(ram) if ram.replace(".", "", 1).isdigit() else None}
            except (KeyError, IndexError, ValueError):
                continue
    return out


def load_sat_factors(path: Optional[str]) -> tuple[dict, dict, set]:
    """Per-thread factors by CPU model and by class: the lower median of the measurements (a conservative pick).

    Columns are found by the header's names. A row with bad solves (a zero, a timeout or no result on a closed
    reference cube) is skipped: it measured a broken build or box, not a CPU. So is a row in mode "slice": unpinned
    lanes on part of a host can spread over idle cores, so they read faster per thread than a loaded whole host.
    So is a whole big-host row (>= 64 threads) that measured the memory system rather than the CPU (12-12): a dual
    9654 with 126 GB read 0.057 per thread at all lanes, the same CPU with 503 GB 0.298, and averaging them would
    misprice every 9654. Evidence first: if the row is part of a lane sweep (rows whose labels differ only by a -L<n> /
    -all suffix), it is left out only if it fell below 70% of the sweep's best (a collapse). A lone row falls back to
    the RAM-estimated knee (ram_gb column). The estimate alone misjudged a 9K84 with 251 GB: knee 192 by RAM / 32 GB,
    but it ran 368 lanes at 86% of its best, so its sticks were likely 16 GB. Starved machines keep their own rows in
    machine-scores.tsv.
    Returns (factor by model, factor by class, models seen only past a knee: shown as "starved-only")."""
    rows, sweep_rows = [], []
    if path and os.path.exists(path):
        col = None
        for line in open(path):
            f = line.rstrip("\n").split("\t")
            if col is None:
                col = {name: k for k, name in enumerate(f)}
                continue
            try:
                if "bad" in col and len(f) > col["bad"] and f[col["bad"]] not in ("0", "-"):
                    continue
                if "label" in col and "m4eq" in col and len(f) > max(col["label"], col["m4eq"]):
                    sweep_rows.append((f[col["label"]], f[col["m4eq"]]))   # a sweep's evidence includes its slice rows
                if "mode" in col and len(f) > col["mode"] and f[col["mode"]] == "slice":
                    continue
                get = lambda k: f[col[k]] if k in col and len(f) > col[k] else "-"
                rows.append((f[col["cpu_name"]], int(f[col["sockets"]]), float(f[col["per_thread"]]),
                             int(get("nproc")) if get("nproc").isdigit() else 0,
                             int(get("lanes")) if get("lanes").isdigit() else 0, get("mode"), get("ram_gb"),
                             get("label"), get("m4eq")))
            except (KeyError, IndexError, ValueError):
                continue
    else:
        rows = [(n, so, pt, 0, 0, "", "-", "", "-") for n, so, pt in SAT_SEED]
    sweep = lambda label: re.sub(r"-(L\d+|all)$", "", label.split(" ")[0]) if label else ""
    num = lambda x: float(x) if x.replace(".", "", 1).isdigit() else None
    sweep_best, sweep_n = {}, {}
    for label, m4eq in sweep_rows:
        k, m = sweep(label), num(m4eq)
        if k and m is not None:
            sweep_best[k] = max(sweep_best.get(k, 0.0), m)
            sweep_n[k] = sweep_n.get(k, 0) + 1
    by_model, by_class, starved_only = {}, {}, set()
    for name, sockets, per_thread, nproc, lanes, mode, ram, label, m4eq in rows:
        disp = lookup_cinebench_score(name)[0]
        if not disp:
            continue                      # e.g. the Apple M4 reference row
        if mode == "whole" and nproc >= BIG_HOST_THREADS:
            k, m = sweep(label), num(m4eq)
            if sweep_n.get(k, 0) >= 2 and m is not None:
                collapsed = m < 0.7 * sweep_best[k]           # the sweep itself shows it
            else:
                knee = mem_knee(disp, sockets, float(ram))[2] if num(ram) else None
                collapsed = bool(knee and lanes > knee)       # no sweep: the RAM estimate decides
            if collapsed:
                starved_only.add(disp)    # a memory measurement, not a CPU one
                continue
        by_model.setdefault(disp, []).append(per_thread)
        c = sat_class(disp, sockets)
        if c:
            by_class.setdefault(c, []).append(per_thread)
    low_median = lambda xs: sorted(xs)[(len(xs) - 1) // 2]
    return ({k: low_median(v) for k, v in by_model.items()}, {k: low_median(v) for k, v in by_class.items()},
            starved_only - set(by_model))


def sat_score(inst: VastInstance, model_f: dict, class_f: dict, egress_gb_per_m4eq_hour: float,
              ingress_gb_per_hour: float, disk_gb: float, show_bids: bool, machines: Optional[dict] = None,
              starved_only: Optional[set] = None) -> Optional[dict]:
    """Projected SAT throughput (in M4 lanes) and total cost of one offer; None without a known CPU or price.

    Precedence: this exact machine's measured best (machine-scores.tsv: whole offers whose RAM still matches), else
    its CPU model's factor, else its class's. Factors are per thread with every thread busy, so a host does
    lanes x factor. A whole host with >= 64 threads also gets the memory rule:
    - knee = 24 lanes per estimated channel (RAM / 32 GB, at most the CPU's channels);
    - knee >= lanes: run every lane (measured on a fed dual 9654 and a 9995WX);
    - else run min(physical cores, knee). Below the core count each lane has a core to itself, and SMT adds ~0 on a
      loaded host, so it does the work of tpc threads: m4eq = factor x min(lanes, tpc x min(run, cores)). That
      reproduces a starved dual 9654 at 57 M4-eq (measured 53).
    - LOW-RAM = the knee is below the physical core count, so the host cannot run one lane per core."""
    disp = inst.cinebench_match
    comp = inst.min_bid if show_bids else (inst.dph_base or inst.dph_total)
    if not disp or not comp or comp <= 0:
        return None
    threads = inst.cpu_cores_effective if 0 < inst.cpu_cores_effective < inst.cpu_cores else inst.cpu_cores
    lanes = max(1, int(threads * LANES_PER_THREAD))
    cls = sat_class(disp, inst.socket_count)
    whole = inst.cpu_cores_effective <= 0 or inst.cpu_cores_effective >= inst.cpu_cores
    est_ch, ch_max, knee = mem_knee(disp, inst.socket_count, inst.ram_gb) if whole else (None, None, None)
    big = whole and threads >= BIG_HOST_THREADS
    # Threads per core: 4 on Xeon Phi, else 2 if the threads outnumber the spec's cores by 1.5x (SMT on). The core
    # count is then derived from the threads, which survives table hacks (the Phi entries list 128 "cores" to keep
    # socket inference at 1) and near-miss matches (a 26-core 6230R matching the 20-core 6230).
    spec_phys = (inst.cpu_spec_cores or 0) * max(1, inst.socket_count)
    tpc = 4 if "Xeon Phi" in disp else (2 if not spec_phys or threads >= 1.5 * spec_phys else 1)
    phys = max(1, int(threads) // tpc)
    run_lanes, low_ram = lanes, False
    if big and knee and knee < lanes:
        run_lanes = max(1, min(phys, knee))
        low_ram = knee < phys
    mc = (machines or {}).get(inst.machine_id) if (whole and inst.machine_id) else None
    if mc and mc.get("ram_gb") and abs(inst.ram_gb - mc["ram_gb"]) > 0.1 * mc["ram_gb"]:
        mc = None                         # its RAM changed since the measurement: the machine was rebuilt
    if mc:
        m4eq, run_lanes, source = mc["best_m4eq"], mc["best_lanes"], "machine"
        factor = m4eq / max(1, run_lanes)
        mem = "STARVED" if mc["starved"] == "yes" else "ok"
    else:
        if disp in model_f:
            factor, source = model_f[disp], "model"
        elif cls in class_f:
            factor, source = class_f[cls], "class"
        else:
            factor, source = None, ("starved-only" if disp in (starved_only or ()) else "unmeasured")
        m4eq = factor * min(lanes, tpc * min(run_lanes, phys)) if factor else None
        mem = "LOW-RAM" if low_ram else ("ok" if big and knee else "-")
    stor = inst.storage_cost * disk_gb / 730.0
    net = inst.inet_down_cost * ingress_gb_per_hour + (inst.inet_up_cost * egress_gb_per_m4eq_hour * m4eq if m4eq else 0.0)
    total = comp + stor + net
    return {"lanes": lanes, "factor": factor, "source": source, "cls": cls or "?", "m4eq": m4eq, "total": total,
            "comp": comp, "hidden": (stor + net) / total, "per_m4eq": total / m4eq if m4eq else None,
            "per_lane": total / run_lanes, "run_lanes": run_lanes, "est_ch": est_ch, "ch_max": ch_max,
            "mem": mem, "gb_per_thread": inst.ram_gb / threads if threads else 0.0}


def print_sat_results(instances: list[VastInstance], scores: dict, top_n: int, min_reliability: float,
                      show_bids: bool, table: str):
    """Rank by $ per M4-equivalent lane-hour; list the best unmeasured offers to probe separately."""
    ok = [i for i in instances if scores.get(i.id) and i.reliability >= min_reliability]
    measured = sorted((i for i in ok if scores[i.id]["m4eq"]), key=lambda i: scores[i.id]["per_m4eq"])
    unmeasured = sorted((i for i in ok if not scores[i.id]["m4eq"]), key=lambda i: scores[i.id]["per_lane"])
    kind = "INTERRUPTIBLE (BID)" if show_bids else "ON-DEMAND"
    print("\n" + "=" * 190)
    print(f"SAT RANKING - {kind}: $ per M4-equivalent lane-hour = total $/hr / (lanes x measured per-thread factor)")
    print(f"factors: {table}; 'machine' = this exact machine measured (machine-scores.tsv), 'model' = this CPU, "
          f"'class' = its generation/memory class; total includes projected network + storage")
    print("Run = lanes to start. Whole hosts >= 64 threads: Ch = memory channels likely populated (RAM / 32 GB) / the "
          "CPU's; knee = 24 lanes per channel; LOW-RAM = the knee is below the core count (check with node_check.sh "
          "after boot); STARVED/ok on a 'machine' row = measured")
    print("=" * 190)
    comp_hdr = "Bid$/hr" if show_bids else "Comp$/hr"
    hdr = (f"{'Rank':<5} {'ID':<9} {'$/M4eq-h':<9} {'Total$/hr':<10} {comp_hdr:<9} {'M4-eq':<7} {'Factor':<15} "
           f"{'Run':<5} {'GB/thr':<7} {'Ch':<7} {'Mem':<8} {'Hidden':<7} {'Up$/GB':<9} {'CPU':<28} {'Class':<15} {'Rel%':<5}")
    print("\n" + hdr)
    print("-" * 190)
    for k, inst in enumerate(measured[:top_n], 1):
        sc = scores[inst.id]
        flag = "!" if inst.inet_up_cost >= 0.03 else " "
        ch = f"{sc['est_ch']}/{sc['ch_max']}" if sc["est_ch"] else "-"
        mem = sc["mem"]
        print(f"{k:<5} {inst.id:<9} ${sc['per_m4eq']:<8.5f} ${sc['total']:<9.3f} ${sc['comp']:<8.3f} {sc['m4eq']:<7.1f} "
              f"{sc['factor']:.3f} {sc['source']:<9} {sc['run_lanes']:<5} {sc['gb_per_thread']:<7.2f} {ch:<7} {mem:<8} "
              f"{sc['hidden']:>5.0%}  ${inst.inet_up_cost:<7.4f}{flag} "
              f"{(inst.cinebench_match or '?')[:27]:<28} {sc['cls']:<15} {inst.reliability*100:>4.0f}%")
    if unmeasured:
        print(f"\nUNMEASURED classes: probe before committing (sat_probe.py, ~3 min). Cheapest per lane. "
              f"starved-only = this CPU was measured only past a host's memory knee:")
        print(f"{'ID':<9} {'$/lane-h':<9} {'Total$/hr':<10} {'Run':<5} {'GB/thr':<7} {'Ch':<7} {'Mem':<8} "
              f"{'Seen':<13} {'CPU':<28} {'Class':<15} {'Rel%':<5}")
        for inst in unmeasured[:10]:
            sc = scores[inst.id]
            ch = f"{sc['est_ch']}/{sc['ch_max']}" if sc["est_ch"] else "-"
            print(f"{inst.id:<9} ${sc['per_lane']:<8.5f} ${sc['total']:<9.3f} {sc['run_lanes']:<5} "
                  f"{sc['gb_per_thread']:<7.2f} {ch:<7} {sc['mem']:<8} {sc['source']:<13} "
                  f"{(inst.cinebench_match or '?')[:27]:<28} {sc['cls']:<15} {inst.reliability*100:>4.0f}%")
    print(f"\nSUMMARY: {len(instances)} offers | {len(measured)} with a measured model or class | "
          f"{len(unmeasured)} unmeasured")


def main():
    import argparse
    
    parser = argparse.ArgumentParser(description="Find cost-efficient Vast.ai instances by CPU performance")
    parser.add_argument("--api-key", "-k", help="Vast.ai API key (or set VAST_API_KEY env var)")
    parser.add_argument("--top", "-n", type=int, default=25, help="Number of results (default: 25)")
    parser.add_argument("--min-reliability", "-r", type=float, default=0.9, help="Min reliability 0-1 (default: 0.9)")
    parser.add_argument("--show-all", action="store_true", help="Show all (no reliability filter)")
    parser.add_argument("--show-bids", action="store_true", help="Show interruptible (bid) pricing instead of on-demand")
    parser.add_argument("--rentable-only", action="store_true", help="Only show rentable instances")
    parser.add_argument("--include-unverified", action="store_true", help="Include unverified hosts (higher risk, potentially lower price)")
    parser.add_argument("--min-cuda", type=float, default=0, help="Minimum CUDA version required (e.g., 12.0)")
    parser.add_argument("--cpu-arch", choices=["amd64", "arm64"], help="Filter by CPU architecture")
    parser.add_argument("--egress-gb-per-kcb-hour", type=float, default=0.0,
                        help="Projected upload from the instance (results coming home), GB per hour per 1,000 Cinebench "
                             "points of the offer, so it scales with the box. 0 = pure compute (default). Billed GB on "
                             "the wire, after rsync -z: the SAT trial's busiest box (2026-12-11) was ~0.045; others "
                             "0.005-0.012.")
    parser.add_argument("--ingress-gb-per-hour", type=float, default=0.0,
                        help="Projected download into the instance, GB per hour (default 0)")
    parser.add_argument("--disk-gb", type=float, default=8.0,
                        help="Disk you will allocate, GB (default 8, Vast's minimum); billed per GB-month, also while stopped")
    parser.add_argument("--sat", action="store_true",
                        help="Rank for our SAT solver: $ per M4-equivalent lane-hour from measured per-thread factors "
                             "(see --sat-table), instead of $ per Cinebench point. Whole hosts of 64+ threads are held "
                             "to a memory knee (24 lanes per channel likely populated, from RAM); a machine measured "
                             "before (--machine-table) uses its own numbers")
    parser.add_argument("--sat-table", default=SAT_TABLE_DEFAULT,
                        help="sat-factors.tsv (rows from sat_probe.py); built-in trial seed if missing")
    parser.add_argument("--machine-table", default=MACHINE_TABLE_DEFAULT,
                        help="--sat only: machine-scores.tsv, measured curves of exact machines by Vast machine_id")
    parser.add_argument("--egress-gb-per-m4eq-hour", type=float, default=0.05,
                        help="--sat only: billed upload per M4-equivalent lane-hour (default 0.05: the trial's busiest "
                             "box after leaving split certificates on the box; 0.005-0.075 observed)")
    parser.add_argument("--max-up-cost", type=float,
                        help="Drop offers whose upload price is above this, $/GB (e.g. 0.01)")
    parser.add_argument("--snapshot-dir", default=SNAPSHOT_DIR_DEFAULT,
                        help="Where each run saves the fetched market as gzipped JSON (default: VAST_SNAPSHOT_DIR, "
                             "else the external NVMe scratch dir when mounted, else ~/.cache/vast-manager/snapshots)")
    parser.add_argument("--no-snapshot", action="store_true", help="Do not save the market snapshot")
    
    args = parser.parse_args()
    
    # Get API key from args or environment
    api_key = args.api_key or os.environ.get("VAST_API_KEY")
    if not api_key:
        print("Warning: No API key provided. Set VAST_API_KEY or use --api-key")
    
    print("Fetching Vast.ai offers...")
    # verified=True keeps verified hosts only; False drops the filter, so every host is included (fetch_vast_offers).
    offers = fetch_vast_offers(api_key, verified=(not args.include_unverified), allocated_storage=args.disk_gb)
    
    if not offers:
        print("No offers found.")
        return

    if len(offers) >= FETCH_LIMIT:
        print(f"Warning: the API returned the full limit ({FETCH_LIMIT}); the market may be truncated")
    if not args.no_snapshot:
        snap = save_snapshot(offers, args.snapshot_dir, {"verified_only": not args.include_unverified,
                                                         "allocated_storage_gb": args.disk_gb, "limit": FETCH_LIMIT})
        if snap:
            print(f"Market snapshot: {snap} ({len(offers)} offers)")

    print(f"Found {len(offers)} offers, processing...")
    instances = process_offers(offers, args.egress_gb_per_kcb_hour, args.ingress_gb_per_hour, args.disk_gb)
    
    # Apply template compatibility filters
    if args.rentable_only:
        instances = [i for i in instances if i.rentable]
        print(f"  -> {len(instances)} rentable")
    
    if args.min_cuda > 0:
        instances = [i for i in instances if i.cuda_max_good >= args.min_cuda]
        print(f"  -> {len(instances)} with CUDA >= {args.min_cuda}")
    
    if args.cpu_arch:
        instances = [i for i in instances if i.cpu_arch == args.cpu_arch]
        print(f"  -> {len(instances)} with {args.cpu_arch} architecture")

    if args.max_up_cost is not None:
        instances = [i for i in instances if i.inet_up_cost <= args.max_up_cost]
        print(f"  -> {len(instances)} with upload <= ${args.max_up_cost}/GB")
    if args.egress_gb_per_kcb_hour or args.ingress_gb_per_hour:
        print(f"  costs include {args.egress_gb_per_kcb_hour} GB/h up per 1k CB, {args.ingress_gb_per_hour} GB/h down, "
              f"{args.disk_gb:g} GB disk")
    
    min_rel = 0.0 if args.show_all else args.min_reliability
    if args.sat:
        model_f, class_f, starved_only = load_sat_factors(args.sat_table)
        machines = load_machine_scores(args.machine_table)
        table = args.sat_table if os.path.exists(args.sat_table) else "built-in trial seed"
        scores = {i.id: sat_score(i, model_f, class_f, args.egress_gb_per_m4eq_hour, args.ingress_gb_per_hour,
                                  args.disk_gb, args.show_bids, machines, starved_only) for i in instances}
        print_sat_results(instances, scores, args.top, min_rel, args.show_bids, table)
    else:
        print_results(instances, top_n=args.top, min_reliability=min_rel, show_bids=args.show_bids)


if __name__ == "__main__":
    main()