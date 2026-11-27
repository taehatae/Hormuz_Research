"""Post-collection rules decided on 2026-11-27 (no network access, nothing is deleted).

  python collection/apply_rules.py            # dry run: computes everything, writes the report, DB unchanged
  python collection/apply_rules.py --apply    # backs up the DB, then writes the rules below

1. Domains in config `excluded_domains` that still have non-excluded rows: every row -> extract_status
   'excluded', failure_reason 'pre_excluded_domain' (fetched HTML and bodies are kept).
   config `publisher_type` (e.g. vietnam.vn = republisher) -> `publisher_type` column on every row of the domain.
2. repeated_wrong_body (rule S): in the same-domain subset (>= N articles) of a near-duplicate group, lines
   repeated in >= half of the subset are a common block. A success fails when what remains is under
   `unique_min_words` (failure_subreason unique_body_too_short) or has no 'hormuz' (hormuz_only_in_boilerplate).
   Groups come from the last report (`postprocess/near_duplicate_groups.csv`) with excluded members dropped.
3. Cross-domain near-duplicate groups: group id only (no change here).
4. long_doc_type for successes over `long_doc.min_words`: recorded only (success verdict unchanged).
Every verdict change goes to `rejudge_log`. The report (successes, stratum/week shortfalls with the quotas the
collector will use, domain cap) is written to <output_dir>/reports/rules_20261127_<UTC>.md.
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
from sampling import build_frame
from store import Store

LABEL = "rules_20261127"


# ---------------------------------------------------------------- rule 4: long document type
def long_doc_type(title: str, url: str, domain: str, body: str, lc: dict) -> tuple[str, str]:
    """Returns (type, rule that decided it). Order: filing, transcript (source), link_list, page_dump,
    transcript (speaker lines), article, other."""
    t, u = (title or ""), (url or "")
    lines = [x.strip() for x in (body or "").split("\n") if x.strip()]
    words = [len(x.split()) for x in lines] or [0]
    short = sum(w <= lc["short_line_words"] for w in words) / max(len(lines), 1)
    med = float(pd.Series(words).median())
    spk = re.compile(r"^[A-Z][A-Za-z.' -]{1,40}( \(\d\d:\d\d(:\d\d)?\))?:\s|^\(?\d{1,2}:\d\d(:\d\d)?\)?\s")
    spk_share = sum(bool(spk.match(x)) for x in lines) / max(len(lines), 1)
    on = lambda doms: any(domain == d or domain.endswith("." + d) for d in doms)  # noqa: E731
    if (on(lc["filing_domains"]) and re.search(lc["filing_title"], t, re.I)) or \
            re.search(lc["filing_needs_title_on_other_domains"], t, re.I):
        return "filing", "filing title/domain"
    if on(lc["transcript_domains"]) or re.search(lc["transcript_pattern"], f"{t} {u}", re.I):
        return "transcript", "transcript source/title"
    if re.search(lc["link_list_title"], t, re.I) or (
            short >= lc["link_list_min_short_line_share"] and med <= lc["link_list_max_median_line_words"]):
        return "link_list", f"links title or short lines {short:.2f}, median line {med:.0f} words"
    if re.search(lc["page_dump_pattern"], f"{t} {u}", re.I):
        return "page_dump", "live/digest/issue/date-page title or URL"
    if spk_share >= lc["transcript_min_speaker_line_share"] and len(lines) >= lc["transcript_min_lines"]:
        return "transcript", f"speaker lines {spk_share:.2f}"
    if med >= lc["article_min_median_line_words"] and short <= lc["article_max_short_line_share"]:
        return "article", f"median line {med:.0f} words, short lines {short:.2f}"
    return "other", f"median line {med:.0f} words, short lines {short:.2f}"


# ---------------------------------------------------------------- rule 2: repeated wrong body (rule S)
def wrong_body_candidates(nd: pd.DataFrame, s: pd.DataFrame, bodies: pd.Series, rc: dict) -> pd.DataFrame:
    nd = nd[nd["article_id"].isin(s.index)].copy()
    nd["domain_key"] = nd["article_id"].map(s["domain_key"])
    nd["n_same_domain"] = nd.groupby(["near_dup_group_id", "domain_key"])["article_id"].transform("size")
    t = nd[nd["n_same_domain"] >= rc["wrong_body_min_same_domain_group"]]
    rows = []
    for (gid, dom), m in t.groupby(["near_dup_group_id", "domain_key"]):
        bl = {a: [x.strip() for x in (bodies.get(a) or "").split("\n") if x.strip()] for a in m["article_id"]}
        cnt = Counter(x for v in bl.values() for x in set(v))
        need = max(rc["shared_line_min_members"], int(rc["shared_line_min_share"] * len(bl)))
        shared = {x for x, c in cnt.items() if c >= need}
        for a, v in bl.items():
            uniq = " ".join(x for x in v if x not in shared)
            uw = len(uniq.split())
            hz = "hormuz" in uniq.lower()
            sub = "unique_body_too_short" if uw < rc["unique_min_words"] else ("" if hz else "hormuz_only_in_boilerplate")
            rows.append({"near_dup_group_id": gid, "domain_key": dom, "n_same_domain": len(bl), "article_id": a,
                         "week_id": s.at[a, "week_id"], "snippet_match": s.at[a, "snippet_match"],
                         "body_word_count": s.at[a, "body_word_count"], "shared_lines": len(shared),
                         "unique_words": uw, "hormuz_in_unique": hz, "fail": bool(sub), "failure_subreason": sub})
    return pd.DataFrame(rows)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="write the rules to the DB (after a backup)")
    args = ap.parse_args()
    cfg = load_config()
    pc = cfg["postprocess"]
    rc, lc = pc[LABEL], pc["long_doc"]
    out = project_path(cfg["output_dir"])
    db = out / cfg["runs"]["db"]
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = None
    if args.apply:
        backup = out / f"collection.before_{LABEL}_{ts}.sqlite3"
        src, dst = sqlite3.connect(db), sqlite3.connect(backup)
        src.backup(dst)
        dst.close()
        src.close()
        store = Store(db)  # adds new columns
        con = store.con
    else:
        con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)

    att = pd.read_sql("SELECT * FROM attempts", con)
    cand = load_candidates(cfg).set_index("article_id")
    n_before = int((att["extract_status"] == "success").sum())

    # ---- rule 1: exclusion and publisher_type
    exc = att["article_id"].map(cand["excluded_by"]).fillna("")
    to_ex = att[(exc != "") & (att["extract_status"] != "excluded")]
    ex_tab = pd.crosstab(exc[to_ex.index], to_ex["extract_status"].fillna("")).reset_index(names="excluded_by") \
        if len(to_ex) else pd.DataFrame()
    ex_ids = set(to_ex["article_id"])
    ex_succ_sha = set(to_ex.loc[to_ex["extract_status"] == "success", "body_sha1"])
    remain = att[~att["article_id"].isin(ex_ids) & (att["extract_status"] == "success")]
    orphan = att[(att["failure_reason"] == "exact_duplicate") & ~att["article_id"].isin(ex_ids)
                 & att["body_sha1"].isin(ex_succ_sha) & ~att["body_sha1"].isin(set(remain["body_sha1"]))]
    ptype = cfg.get("publisher_type", {})

    # ---- rule 2: repeated_wrong_body
    s = remain.set_index("article_id")
    bodies = pd.read_sql("SELECT a.article_id, b.body FROM attempts a JOIN bodies b USING(article_id) "
                         "WHERE a.extract_status='success'", con).set_index("article_id")["body"]
    nd = pd.read_csv(out / "postprocess" / "near_duplicate_groups.csv", usecols=["article_id", "near_dup_group_id"])
    # earlier repeated_wrong_body failures stay in the group base, so re-running gives the same result
    prev_wb = att[(att["failure_reason"] == "repeated_wrong_body") & ~att["article_id"].isin(ex_ids)].set_index("article_id")
    if len(prev_wb):
        bodies = pd.concat([bodies, pd.read_sql(
            "SELECT a.article_id, b.body FROM attempts a JOIN bodies b USING(article_id) "
            "WHERE a.failure_reason='repeated_wrong_body'", con).set_index("article_id")["body"]])
    wb = wrong_body_candidates(nd, pd.concat([s, prev_wb]), bodies, rc)
    wb_fail = wb[wb["fail"] & wb["article_id"].isin(s.index)] if len(wb) else wb
    s = s[~s.index.isin(set(wb_fail["article_id"]))]

    # ---- rule 4: long_doc_type (successes remaining after rules 1-2)
    long_ids = s.index[pd.to_numeric(s["body_word_count"], errors="coerce") > lc["min_words"]]
    ld = pd.DataFrame([{"article_id": a, "domain_key": s.at[a, "domain_key"], "body_word_count": int(s.at[a, "body_word_count"]),
                        "title": cand.at[a, "title"], "url": s.at[a, "url"],
                        **dict(zip(["long_doc_type", "rule"], long_doc_type(cand.at[a, "title"], s.at[a, "url"],
                                                                             s.at[a, "domain_key"], bodies.get(a, ""), lc)))}
                       for a in long_ids]).sort_values("body_word_count", ascending=False)

    if args.apply:
        at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        log = "INSERT INTO rejudge_log VALUES (?,?,?,?,?,?,?)"
        with store.lock:
            con.execute("BEGIN")
            con.execute("CREATE TABLE IF NOT EXISTS rejudge_log (article_id TEXT, at TEXT, old_status TEXT, old_reason TEXT, "
                        "new_status TEXT, new_reason TEXT, judged_with TEXT)")
            for r in to_ex.itertuples():
                con.execute("UPDATE attempts SET extract_status='excluded', failure_reason='pre_excluded_domain' "
                            "WHERE article_id=?", (r.article_id,))
                con.execute(log, (r.article_id, at, r.extract_status, r.failure_reason, "excluded", "pre_excluded_domain", LABEL))
            for dom, typ in ptype.items():
                con.execute("UPDATE attempts SET publisher_type=? WHERE domain_key=? OR domain_key LIKE ?", (typ, dom, f"%.{dom}"))
            for r in wb_fail.itertuples():
                con.execute("UPDATE attempts SET extract_status='failed', failure_reason='repeated_wrong_body', "
                            "failure_subreason=? WHERE article_id=?", (r.failure_subreason, r.article_id))
                con.execute(log, (r.article_id, at, "success", None, "failed", "repeated_wrong_body", LABEL + ":rule_S"))
            for r in ld.itertuples():
                con.execute("UPDATE attempts SET long_doc_type=? WHERE article_id=?", (r.long_doc_type, r.article_id))
            con.execute("COMMIT")
        store.event(LABEL, LABEL, json.dumps({"backup": backup.name, "excluded_rows": len(to_ex),
                                              "excluded_successes": int((to_ex["extract_status"] == "success").sum()),
                                              "repeated_wrong_body": len(wb_fail), "long_doc_type_rows": len(ld),
                                              "publisher_type": ptype}))

    rep = out / "reports"
    rep.mkdir(exist_ok=True)
    wb.to_csv(rep / f"{LABEL}_{ts}_wrong_body.csv", index=False, encoding="utf-8-sig")
    ld.to_csv(rep / f"{LABEL}_{ts}_long_docs.csv", index=False, encoding="utf-8-sig")

    # ---- counts with the quotas the collector will use (recomputed from the current config)
    _, weeks = build_frame(cfg)
    sw = s.groupby("week_id").size()
    wk = pd.DataFrame([{"week_id": w.week_id, "stratum": w.stratum, "quota": w.quota,
                        "successes": int(sw.get(w.week_id, 0))} for w in weeks])
    wk["shortfall"] = (wk["quota"] - wk["successes"]).clip(lower=0)
    wk["over"] = (wk["successes"] - wk["quota"]).clip(lower=0)
    st = wk.groupby("stratum")[["quota", "successes", "shortfall", "over"]].sum().reset_index()
    cap = int(round(cfg["sampling"]["domain_cap_share"] * cfg["sampling"]["target_success_total"]))
    dom = s.groupby("domain_key").size().sort_values(ascending=False).rename("successes").reset_index()
    wb_g = (wb.groupby(["near_dup_group_id", "domain_key"])
            .agg(n=("article_id", "size"), shared_lines=("shared_lines", "first"),
                 unique_words_median=("unique_words", "median"), failed=("fail", "sum"),
                 unique_body_too_short=("failure_subreason", lambda x: int((x == "unique_body_too_short").sum())),
                 hormuz_only_in_boilerplate=("failure_subreason", lambda x: int((x == "hormuz_only_in_boilerplate").sum())))
            .reset_index().sort_values("n", ascending=False)) if len(wb) else pd.DataFrame()
    L = [f"# 정리 규칙 반영 결과 ({LABEL}, 네트워크 미사용)", "",
         f"- 모드: **{'적용(--apply)' if args.apply else '시험 계산(DB 변경 없음)'}**" + (f", 백업 `{backup.name}`" if backup else ""),
         f"- 성공: **{n_before:,} → {len(s):,}** (제외 {int((to_ex['extract_status'] == 'success').sum()):,}건, "
         f"repeated_wrong_body {len(wb_fail):,}건)", "",
         "## 1. 사전 제외 도메인 (이번 실행에서 새로 바뀐 기록)", "", md(ex_tab) if len(ex_tab) else "(없음)", "",
         f"- 바뀐 기록 {len(to_ex):,}건 → `pre_excluded_domain` (HTML·본문 보존, `rejudge_log` 기록)",
         f"- 대표 본문이 제외 도메인에 있던 `exact_duplicate`: {len(orphan)}건 "
         + ", ".join(f"{r.domain_key} ({r.article_id})" for r in orphan.itertuples()) + " (판정 그대로 둠)",
         f"- publisher_type: {ptype}", "",
         "## 2. repeated_wrong_body (규칙 S)", "", md(wb_g) if len(wb_g) else "(없음)", "",
         "## 4. long_doc_type (기록만)", "",
         md(ld["long_doc_type"].value_counts().rename_axis("long_doc_type").reset_index(name="count")) if len(ld) else "(없음)", "",
         "## 6. 다시 센 결과 (수집기가 쓸 재계산 할당 기준)", "", md(st), "",
         md(wk[(wk["shortfall"] > 0) | (wk["over"] > 0)]), "",
         f"### 도메인 상한 ({cap}건)", "",
         f"- 상한 도달: {', '.join(dom.loc[dom['successes'] >= cap, 'domain_key']) or '없음'}", "", md(dom.head(10)), ""]
    (rep / f"{LABEL}_{ts}.md").write_text("\n".join(L), encoding="utf-8")
    print("\n".join(L))


if __name__ == "__main__":
    main()
