"""Domain-wide common-block removal -> body_clean (no network access, verdicts unchanged).

  python collection/boilerplate.py            # dry run: computes and writes the report, DB unchanged
  python collection/boilerplate.py --apply    # backs up the DB, writes body_clean and the metrics
  python collection/boilerplate.py --apply --judge   # also turns successes into failures by config boilerplate.judge:
      clean body without 'hormuz' -> boilerplate_only_hormuz, else under min_words -> too_short_after_clean.
      Not judged: domains under judge.min_domain_successes (boilerplate_scope judgement_skipped_small_domain)
      and judge.exempt_domains (judgement_skipped_exempt). Only success -> failed; logged in rejudge_log.

For every domain (domain_key) with >= `min_domain_successes` successes, a line (stripped, counted once per
article) that appears in >= `line_min_share` of that domain's successes is a common block line and is removed.
Domains with fewer successes keep body_clean = body (boilerplate_scope = 'too_few_articles').
The original body in `bodies` is never changed; body_clean goes to the table `bodies_clean`, and
boilerplate_scope / boilerplate_ratio (removed words / body words) / clean_word_count / clean_hormuz_count
go to `attempts`.

The report shows how many successes would lose every 'hormuz' (hormuz_only_in_boilerplate) or drop under
`unique_min_words`, by domain, with examples, and checks whether real article text was removed
(long sentence-like removed lines, removed lines that mention hormuz, domains whose articles are mostly removed).
Writes <output_dir>/reports/boilerplate_<UTC>.md, boilerplate_<UTC>_articles.csv, boilerplate_<UTC>_lines.csv.
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
from collections import Counter
from datetime import datetime, timezone

import pandas as pd

from common import load_candidates, load_config, project_path
from run_report import md
from store import Store

HZ = re.compile(r"hormuz", re.I)
SENT = re.compile(r"(?<=[.!?])\s+|\n+")


def lines_of(body: str) -> list[str]:
    return [x.strip() for x in (body or "").split("\n") if x.strip()]


def hormuz_context(body: str, n: int) -> str:
    sents = [x.strip() for x in SENT.split(body or "") if x.strip()]
    for i, x in enumerate(sents):
        if HZ.search(x):
            return " / ".join(sents[max(0, i - n): i + n + 1])
    return ""


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="write body_clean and metrics to the DB (after a backup)")
    ap.add_argument("--judge", action="store_true",
                    help="with --apply: turn successes into failures by the body_clean rules in config boilerplate.judge")
    args = ap.parse_args()
    if args.judge and not args.apply:
        ap.error("--judge needs --apply")
    cfg = load_config()
    bc = cfg["postprocess"]["boilerplate"]
    out = project_path(cfg["output_dir"])
    db = out / cfg["runs"]["db"]
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    s = pd.read_sql("SELECT a.article_id, a.domain_key, a.url, a.body_word_count, a.hormuz_mention_count, b.body "
                    "FROM attempts a JOIN bodies b USING(article_id) WHERE a.extract_status='success'", con)
    con.close()
    title = load_candidates(cfg).set_index("article_id")["title"]
    s["title"] = s["article_id"].map(title)
    s["lines"] = s["body"].map(lines_of)

    rows, line_rows = [], []
    for dom, g in s.groupby("domain_key"):
        n = len(g)
        if n < bc["min_domain_successes"]:
            for r in g.itertuples():
                rows.append({"article_id": r.article_id, "domain_key": dom, "domain_successes": n,
                             "boilerplate_scope": "too_few_articles", "body_clean": r.body})
            continue
        cnt = Counter(x for v in g["lines"] for x in set(v))
        shared = {x: c for x, c in cnt.items() if c >= bc["line_min_share"] * n}
        for x, c in shared.items():
            line_rows.append({"domain_key": dom, "domain_successes": n, "articles_with_line": c,
                              "share": round(c / n, 3), "line_words": len(x.split()),
                              "has_hormuz": bool(HZ.search(x)), "sentence_like": bool(re.search(r"[.!?][\"'”’)]?$", x)),
                              "line": x})
        for r in g.itertuples():
            rows.append({"article_id": r.article_id, "domain_key": dom, "domain_successes": n,
                         "boilerplate_scope": "domain",
                         "body_clean": "\n".join(x for x in r.lines if x not in shared)})
    a = pd.DataFrame(rows).merge(s[["article_id", "title", "url", "body", "body_word_count"]], on="article_id")
    a["body_words"] = a["body"].str.split().str.len()
    a["clean_word_count"] = a["body_clean"].str.split().str.len()
    a["boilerplate_ratio"] = (1 - a["clean_word_count"] / a["body_words"].clip(lower=1)).round(4)
    a["clean_hormuz_count"] = a["body_clean"].str.count(HZ)
    a["hormuz_only_in_boilerplate"] = (a["clean_hormuz_count"] == 0)
    a["clean_under_min_words"] = a["clean_word_count"] < bc["unique_min_words"]
    lines = pd.DataFrame(line_rows)

    # ---- verdicts on body_clean (config boilerplate.judge); small and exempt domains are not judged
    jc = bc["judge"]
    exempt = a["domain_key"].map(lambda d: any(d == x or d.endswith("." + x) for x in jc["exempt_domains"]))
    small = (a["boilerplate_scope"] == "domain") & (a["domain_successes"] < jc["min_domain_successes"])
    a.loc[small, "boilerplate_scope"] = "judgement_skipped_small_domain"
    a.loc[(a["boilerplate_scope"] == "domain") & exempt, "boilerplate_scope"] = "judgement_skipped_exempt"
    judged = a["boilerplate_scope"] == "domain"
    a["new_failure"] = ""
    a.loc[judged & a["clean_under_min_words"], "new_failure"] = jc["too_short_reason"]
    a.loc[judged & (a["clean_hormuz_count"] == 0), "new_failure"] = jc["no_hormuz_reason"]  # takes precedence
    changes = a[a["new_failure"] != ""]

    if args.apply:
        backup = out / f"collection.before_boilerplate_{ts}.sqlite3"
        src, dst = sqlite3.connect(db), sqlite3.connect(backup)
        src.backup(dst)
        dst.close()
        src.close()
        store = Store(db)
        c = store.con
        with store.lock:
            c.execute("BEGIN")
            c.execute("CREATE TABLE IF NOT EXISTS bodies_clean (article_id TEXT PRIMARY KEY, body_clean TEXT)")
            c.executemany("INSERT OR REPLACE INTO bodies_clean VALUES (?,?)", a[["article_id", "body_clean"]].itertuples(index=False))
            c.executemany("UPDATE attempts SET boilerplate_scope=?, boilerplate_ratio=?, clean_word_count=?, clean_hormuz_count=? "
                          "WHERE article_id=?",
                          [(r.boilerplate_scope, float(r.boilerplate_ratio), int(r.clean_word_count), int(r.clean_hormuz_count),
                            r.article_id) for r in a.itertuples()])
            if args.judge:
                at = datetime.now(timezone.utc).isoformat(timespec="seconds")
                c.execute("CREATE TABLE IF NOT EXISTS rejudge_log (article_id TEXT, at TEXT, old_status TEXT, old_reason TEXT, "
                          "new_status TEXT, new_reason TEXT, judged_with TEXT)")
                for r in changes.itertuples():
                    c.execute("UPDATE attempts SET extract_status='failed', failure_reason=? WHERE article_id=? "
                              "AND extract_status='success'", (r.new_failure, r.article_id))
                    c.execute("INSERT INTO rejudge_log VALUES (?,?,?,?,?,?,?)",
                              (r.article_id, at, "success", None, "failed", r.new_failure, "boilerplate_judge"))
            c.execute("COMMIT")
        store.event("boilerplate", "boilerplate", json.dumps({"backup": backup.name, "articles": len(a),
                                                              "judged_failures": len(changes) if args.judge else 0,
                                                              **{k: v for k, v in bc.items() if k != "judge"}, "judge": jc}))

    rep = out / "reports"
    rep.mkdir(exist_ok=True)
    a.drop(columns=["body", "body_clean"]).to_csv(rep / f"boilerplate_{ts}_articles.csv", index=False, encoding="utf-8-sig")
    lines.to_csv(rep / f"boilerplate_{ts}_lines.csv", index=False, encoding="utf-8-sig")

    # ---------------- report
    dm = a[a["boilerplate_scope"] != "too_few_articles"]  # body_clean computed at domain level (judged or not)
    seed = cfg["sampling"]["random_seed"]

    def by_domain(flag: str) -> pd.DataFrame:
        t = dm.groupby("domain_key").agg(successes=("article_id", "size"), flagged=(flag, "sum"),
                                         median_ratio=("boilerplate_ratio", "median")).reset_index()
        t["flagged_pct"] = (100 * t["flagged"] / t["successes"]).round(1)
        return t[t["flagged"] > 0].sort_values("flagged", ascending=False).head(bc["top_domains_n"])

    def examples(df: pd.DataFrame) -> list[str]:
        L = []
        for r in df.sample(min(bc["examples_n"], len(df)), random_state=seed).itertuples():
            L += [f"- **{r.title}** ({r.domain_key}, 원 본문 {r.body_words}단어 → 정제 {r.clean_word_count}단어, "
                  f"제거 비율 {r.boilerplate_ratio:.2f}, 정제 후 hormuz {r.clean_hormuz_count}회)",
                  f"  - {r.url}",
                  f"  - 원 본문 hormuz 앞뒤: {hormuz_context(r.body, bc['context_sentences'])[:500]!r}"]
        return L

    hz_only, short = dm[dm["hormuz_only_in_boilerplate"]], dm[dm["clean_under_min_words"]]
    both = dm[dm["hormuz_only_in_boilerplate"] | dm["clean_under_min_words"]]
    dom_sum = dm.groupby("domain_key").agg(successes=("article_id", "size"), median_ratio=("boilerplate_ratio", "median"))
    ln = lines if len(lines) else pd.DataFrame(columns=["domain_key", "line_words", "has_hormuz", "sentence_like", "share", "line"])
    long_sent = ln[(ln["line_words"] >= bc["check_removed_line_min_words"]) & ln["sentence_like"]]
    hz_lines = ln[ln["has_hormuz"]]
    high = dom_sum[dom_sum["median_ratio"] >= bc["check_high_ratio"]].sort_values("successes", ascending=False)
    ratio_q = dm["boilerplate_ratio"].quantile([.25, .5, .75, .9, .99]).round(3)
    scope_tab = a["boilerplate_scope"].value_counts().rename_axis("boilerplate_scope").reset_index(name="articles")
    ch_dom = (changes.groupby(["domain_key", "new_failure"]).size().unstack(fill_value=0)
              .assign(total=lambda d: d.sum(axis=1)).sort_values("total", ascending=False).reset_index()) if len(changes) else pd.DataFrame()

    L = ["# 도메인 전체 공통 블록 제거 (body_clean, 네트워크 미사용)", "",
         f"- 모드: **{'적용(--apply)' if args.apply else '시험 계산(DB 변경 없음)'}**"
         + (f", **정제 본문 기준 재판정(--judge)**" if args.judge else ", 판정 변경 없음"),
         "", "## 0. 정제 본문 기준 판정 " + ("(DB 반영)" if args.judge else "(적용하면 바뀔 건, DB 미반영)"), "",
         f"- 판정 대상: 성공 {jc['min_domain_successes']}건 이상 도메인, 예외 {jc['exempt_domains']} 제외. "
         f"정제 후 hormuz 없음 → `{jc['no_hormuz_reason']}`, 그렇지 않고 {jc['min_words']}단어 미만 → `{jc['too_short_reason']}`",
         f"- 성공 → 실패: **{len(changes):,}건** "
         + str(changes["new_failure"].value_counts().to_dict() if len(changes) else {}), "",
         md(scope_tab), "", "### 도메인별", "", md(ch_dom) if len(ch_dom) else "(없음)", "",
         f"- 기준: 성공 {bc['min_domain_successes']}건 이상 도메인에서 기사 {int(bc['line_min_share'] * 100)}% 이상에 똑같이 나오는 줄(앞뒤 공백 제거, 기사당 1회) = 공통 블록",
         f"- 성공 {len(a):,}건 중 도메인 단위 계산 **{len(dm):,}건** (도메인 {dm['domain_key'].nunique():,}개), "
         f"성공 {bc['min_domain_successes']}건 미만 도메인이라 body_clean = body: **{int((a['boilerplate_scope'] == 'too_few_articles').sum()):,}건** "
         f"(도메인 {a.loc[a['boilerplate_scope'] == 'too_few_articles', 'domain_key'].nunique():,}개)",
         f"- 공통 블록 줄: {len(ln):,}개 (도메인 {ln['domain_key'].nunique() if len(ln) else 0}개). "
         f"제거 비율 분위수(도메인 단위 계산분): {ratio_q.to_dict()}",
         f"- 제거 비율 0인 기사: {int((dm['boilerplate_ratio'] == 0).sum()):,}건", "",
         "## 1. 정제 후 hormuz가 남지 않는 성공 건 (hormuz_only_in_boilerplate)", "",
         f"**{len(hz_only):,}건** ({100 * len(hz_only) / len(a):.2f}%)", "", "### 도메인별 상위", "",
         md(by_domain("hormuz_only_in_boilerplate")), "", "### 예시", ""] + examples(hz_only) + [
         "", f"## 2. 정제 후 {bc['unique_min_words']}단어 미만이 되는 성공 건", "",
         f"**{len(short):,}건** ({100 * len(short) / len(a):.2f}%)", "", "### 도메인별 상위", "",
         md(by_domain("clean_under_min_words")), "", "### 예시", ""] + examples(short) + [
         "", f"두 조건 중 하나라도 해당: **{len(both):,}건** ({100 * len(both) / len(a):.2f}%)", "",
         "## 3. 공통 블록이 실제 본문을 지웠는지 점검", "",
         f"### 3-1. 문장 형태의 긴 공통 줄({bc['check_removed_line_min_words']}단어 이상, 마침표 등으로 끝남): "
         f"{len(long_sent):,}줄, 도메인 {long_sent['domain_key'].nunique()}개", "",
         "정형 문구 기사(시세·일정 안내 등)나 매번 붙는 설명 문단일 수 있다. 줄 수가 많은 도메인:", "",
         md(long_sent.groupby("domain_key").agg(lines=("line", "size"), max_share=("share", "max"),
                                                 domain_successes=("domain_successes", "first"))
            .sort_values("lines", ascending=False).head(15).reset_index()), "", "예시:", ""] + [
         f"- {r.domain_key} (기사 {r.share:.0%}에 등장, {r.line_words}단어): {r.line[:220]!r}"
         for r in long_sent.sort_values(["line_words"], ascending=False).drop_duplicates("domain_key").head(12).itertuples()] + [
         "", f"### 3-2. hormuz가 들어 있는 공통 줄: {len(hz_lines):,}줄, 도메인 {hz_lines['domain_key'].nunique()}개", "",
         "사이드바 기사 제목이면 제거가 맞고, 매번 붙는 해설 문단이면 실제 본문일 수 있다.", ""] + [
         f"- {r.domain_key} (기사 {r.share:.0%}, {r.line_words}단어): {r.line[:220]!r}"
         for r in hz_lines.sort_values("share", ascending=False).head(20).itertuples()] + [
         "", f"### 3-3. 기사 대부분이 지워지는 도메인 (제거 비율 중앙값 ≥ {bc['check_high_ratio']}): {len(high)}개", "",
         md(high.head(20).reset_index()), ""]
    for d in high.head(3).index:
        r = dm[dm["domain_key"] == d].iloc[0]
        L += [f"- {d} 예: **{r['title']}** — 원 본문 {r['body_words']}단어 → 정제 {r['clean_word_count']}단어. "
              f"원 본문 앞: {r['body'][:200]!r} / 정제 본문: {r['body_clean'][:200]!r}"]
    L += ["", f"건별: `reports/boilerplate_{ts}_articles.csv`, 공통 블록 줄: `reports/boilerplate_{ts}_lines.csv`", ""]
    (rep / f"boilerplate_{ts}.md").write_text("\n".join(L), encoding="utf-8")
    print("\n".join(L))


if __name__ == "__main__":
    main()
