"""FAZ 07-A performans istatistikleri — bağımlılıksız (torch/cv2/numpy yok), dedektör, outbox ve araçlarca paylaşılır.

Yüzdelik kuralı: doğrusal enterpolasyon (numpy 'linear' ile aynı) + EN AZ ÖRNEK şartı. Yetersiz örnekte değer
uydurulmaz: ilgili yüzdelik None olur ve 'insufficient' listesinde adı geçer. Eşikler kuyruk yüzdeliğinin en az bir
örnekle desteklenmesi içindir: p95 için >= 20 (1 / (1 - 0.95)), p99 için >= 100 örnek.

Pencere: tüm örnek tamponları SINIRLIDIR (deque(maxlen)); uzun çalışmada bellek sabit kalır."""
import math
from collections import deque

MIN_SAMPLES = {50: 5, 90: 10, 95: 20, 99: 100}
SAMPLING_NOTE = "sliding window of the most recent samples; linear interpolation; min samples p50>=5 p95>=20 p99>=100"


def _clean(values) -> list:
    out = []
    for v in values:
        if v is None or isinstance(v, bool):
            continue
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if math.isfinite(f):
            out.append(f)
    return sorted(out)


def quantile(xs: list, p: float) -> float:
    """Sıralı listede doğrusal enterpolasyonlu yüzdelik (xs boş olmamalı)."""
    k = (len(xs) - 1) * p / 100
    f = int(k)
    c = min(f + 1, len(xs) - 1)
    return xs[f] + (xs[c] - xs[f]) * (k - f)


def summarize(values, ps=(50, 95, 99), nd: int = 3, min_samples: dict | None = None) -> dict:
    """{'n', 'p50', 'p95', 'p99', 'max', 'insufficient': [...]}. NaN/inf/None/bool örnekler sayılmaz."""
    rules = MIN_SAMPLES if min_samples is None else min_samples
    xs = _clean(values)
    out = {"n": len(xs)}
    short = []
    for p in ps:
        need = rules.get(p, 1)
        if len(xs) >= max(1, need):
            out[f"p{p}"] = round(quantile(xs, p), nd)
        else:
            out[f"p{p}"] = None
            short.append(f"p{p}")
    out["max"] = round(xs[-1], nd) if xs else None
    out["insufficient"] = short
    return out


class Window:
    """Sınırlı örnek penceresi (son N örnek). append O(1); summary yalnız okunduğunda sıralar."""

    def __init__(self, maxlen: int = 600):
        self.buf = deque(maxlen=max(1, int(maxlen)))
        self.total = 0                                    # pencereden düşenler dahil toplam örnek sayısı

    def add(self, v) -> None:
        if v is None or isinstance(v, bool):
            return
        try:
            f = float(v)
        except (TypeError, ValueError):
            return
        if math.isfinite(f):
            self.buf.append(f)
            self.total += 1

    def __len__(self) -> int:
        return len(self.buf)

    def summary(self, ps=(50, 95, 99), nd: int = 3) -> dict:
        s = summarize(list(self.buf), ps, nd)
        s["window"] = self.buf.maxlen
        s["total"] = self.total
        return s


# FAZ 07-B: süreç ömrü boyunca birikimli gecikme histogramı. Kayan pencere (Window) yalnız son N kareyi gösterir;
# tüm koşu yüzdeliği ham örnek saklamadan ancak sabit kovalı sayaçla bulunur. Plan eşikleri (30, 45, 80, 100, 250,
# 500 ms) birer kova SINIRIDIR: "eşiği aşan oran" bu değerlerde kesindir, diğer yüzdelikler kova aralığı olarak verilir.
HIST_EDGES_MS = (1, 2, 3, 5, 7.5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 60, 70, 80, 90, 100, 120, 150, 200, 250, 300,
                 400, 500, 750, 1000, 2000, 5000)
HIST_SCHEMA = "hist-v1"


class LatencyHistogram:
    """Kova i: edges[i-1] < v <= edges[i] (ilk kova v <= edges[0]); son kova (taşma) v > edges[-1]. Bellek sabit."""

    def __init__(self, edges=HIST_EDGES_MS):
        self.edges = tuple(edges)
        self.counts = [0] * (len(self.edges) + 1)
        self.n = 0
        self.max = None

    def add(self, v) -> None:
        if v is None or isinstance(v, bool):
            return
        try:
            f = float(v)
        except (TypeError, ValueError):
            return
        if not math.isfinite(f):
            return
        lo, hi = 0, len(self.edges)                    # ilk f <= edge olan kova (bisect_left)
        while lo < hi:
            mid = (lo + hi) // 2
            if self.edges[mid] < f:
                lo = mid + 1
            else:
                hi = mid
        self.counts[lo] += 1
        self.n += 1
        self.max = f if self.max is None or f > self.max else self.max

    def to_dict(self) -> dict:
        return {"schema": HIST_SCHEMA, "n": self.n, "counts": list(self.counts),
                "max": round(self.max, 3) if self.max is not None else None}


def hist_share_above(counts, x: float, edges=HIST_EDGES_MS):
    """x'i AŞAN örnek oranı. x bir kova sınırıysa kesin; değilse x'i içeren kova 'aşan' sayılır (üst sınır)."""
    n = sum(counts)
    if not n:
        return None
    k = next((i for i, e in enumerate(edges) if e >= x), len(edges))   # x'in düştüğü kova
    above = sum(counts[k + 1:]) + (0 if k < len(edges) and edges[k] == x else counts[k])
    return above / n


def hist_quantile_bounds(counts, p: float, edges=HIST_EDGES_MS, min_samples: dict | None = None):
    """p. yüzdeliğin bulunduğu kovanın (alt, üst] sınırları; taşma kovasında üst None. Az örnekte None."""
    n = sum(counts)
    need = (MIN_SAMPLES if min_samples is None else min_samples).get(int(p), 1)
    if n < max(1, need):
        return None
    rank = math.ceil(p / 100 * n)                      # en küçük k: ilk k örnek oranı >= p
    cum = 0
    for i, c in enumerate(counts):
        cum += c
        if cum >= rank:
            return (edges[i - 1] if i > 0 else 0.0, edges[i] if i < len(edges) else None)
    return None


class RateWindow:
    """Kayan zaman penceresinde olay hızı (ör. işlenen kare/sn). Zaman damgaları monotonic saatten gelir.

    hız = (penceredeki olay sayısı - 1) / (şimdi - penceredeki ilk olay); yani son olaydan sonra akış durursa hız
    düşer (eski değer 'donmaz'). Pencerede 2'den az olay -> 0.0 (gözlem süresi >= min_span ise) ya da None."""

    def __init__(self, window_sec: float = 10.0, maxlen: int = 8192, min_span: float = 1.0):
        self.window_sec = float(window_sec)
        self.min_span = float(min_span)
        self.ts = deque(maxlen=max(2, int(maxlen)))
        self.started = None

    def reset(self) -> None:
        self.ts.clear()
        self.started = None

    def mark(self, now: float) -> None:
        if self.started is None:
            self.started = now
        if self.ts and now < self.ts[-1]:                # monotonic saatte geri gidiş olmaz; olursa yok say
            return
        self.ts.append(now)

    def rate(self, now: float) -> dict:
        lo = now - self.window_sec
        while self.ts and self.ts[0] <= lo:
            self.ts.popleft()
        n = len(self.ts)
        observed = 0.0 if self.started is None else now - self.started
        if n >= 2 and now - self.ts[0] > 0:
            r = (n - 1) / (now - self.ts[0])
        elif self.started is not None and observed >= self.min_span:
            r = 0.0
        else:
            r = None
        return {"rate": round(r, 3) if r is not None else None, "events_in_window": n,
                "window_sec": self.window_sec, "observed_sec": round(min(observed, self.window_sec), 2)}
