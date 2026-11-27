"""Country of the outlet (outlet location) for the final sample, steps 1-2, and a feasibility check
for country-targeted extra collection (calculation only).

  python collection/country.py                    # no network: targets and the number of Wikidata requests
  python collection/country.py --stage wikidata   # Wikidata SPARQL requests (resumable, one line per batch)
  python collection/country.py --stage report     # no network: assign countries, report, CSVs

Step 1: country-code TLD -> country (generic-use ccTLDs and non-country TLDs are not assigned).
Step 2: for the remaining sample domains, Wikidata items whose official website (P856) equals the domain
        (http/https x www/no-www x trailing slash = 8 URL forms). Country: P17 -> else P495 -> else P17 of P159
        (headquarters). Unmatched subdomains are looked up again by their registrable domain (match_level=parent).
        A domain is assigned only when all matched items give exactly one country; several -> 'ambiguous'.
Only Wikidata is contacted, with config `wikidata_user_agent` (contact URL allowed for Wikidata only).
Outputs go to <output_dir>/<country_verification.output_subdir>/.
"""
from __future__ import annotations

import argparse
import json
import re
import time
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import requests

from common import load_candidates, load_config, project_path, registrable_domain
from run_report import md
from sampling import build_frame

DOMAIN_OK = re.compile(r"^[a-z0-9.-]+\.[a-z0-9-]+$")


def cctld_country(domain: str, cv: dict) -> tuple[str, str]:
    """Returns (tld, step-1 country or '')."""
    last = (domain or "").rsplit(".", 1)[-1].lower()
    generic = set(cv["generic_cctlds"]) | set(cv["non_country_tlds"])
    remap = {k.lower(): v.upper() for k, v in cv["cctld_to_iso2"].items()}
    if len(last) == 2 and last.isalpha() and last not in generic:
        return last, remap.get(last, last.upper())
    return last, ""


def url_forms(domain: str) -> list[str]:
    return [f"{p}://{w}{domain}{s}" for p in ("http", "https") for w in ("", "www.") for s in ("", "/")]


def sparql(domains: list[str]) -> str:
    vals = " ".join(f"<{u}>" for d in domains for u in url_forms(d))
    return ("SELECT ?site ?item ?label ?p17 ?p495 ?hq17 WHERE { VALUES ?site { " + vals + " } "
            "?item wdt:P856 ?site . "
            "OPTIONAL { ?item rdfs:label ?label FILTER(lang(?label) = 'en') } "
            "OPTIONAL { ?item wdt:P17 ?c1 . ?c1 wdt:P297 ?p17 . } "
            "OPTIONAL { ?item wdt:P495 ?c2 . ?c2 wdt:P297 ?p495 . } "
            "OPTIONAL { ?item wdt:P159 ?hq . ?hq wdt:P17 ?c3 . ?c3 wdt:P297 ?hq17 . } }")


def site_domain(url: str) -> str:
    h = re.sub(r"^https?://", "", url).split("/")[0].lower()
    return h[4:] if h.startswith("www.") else h


def load_sample(cfg: dict) -> pd.DataFrame:
    import sqlite3
    out = project_path(cfg["output_dir"])
    con = sqlite3.connect(f"file:{(out / cfg['runs']['db']).as_posix()}?mode=ro", uri=True)
    att = pd.read_sql("SELECT article_id, domain_key, week_id, stratum, extract_status, request_sent FROM attempts", con)
    ev = pd.read_sql("SELECT detail FROM events WHERE kind='domain_skipped_after_failures'", con)
    con.close()
    return att, set(ev["detail"])


def targets(succ_domains: pd.Series, cv: dict) -> pd.DataFrame:
    d = pd.DataFrame({"domain_key": succ_domains.index, "articles": succ_domains.values})
    d[["tld", "step1"]] = d["domain_key"].map(lambda x: cctld_country(x, cv)).tolist()
    return d


def run_wikidata(cfg: dict, cv: dict, dest, todo: list[str], level: str) -> None:
    log = dest / "wikidata_batches.jsonl"
    done = set()
    if log.exists():
        for line in log.read_text(encoding="utf-8").splitlines():
            r = json.loads(line)
            if r.get("ok"):
                done |= {(level_, d) for level_, d in [(r["level"], x) for x in r["domains"]]}
    todo = [d for d in todo if (level, d) not in done and DOMAIN_OK.match(d)]
    batch = int(cv["wikidata_batch_domains"])
    headers = {"User-Agent": cv["wikidata_user_agent"], "Accept": "application/sparql-results+json"}
    timeout = tuple(cv["wikidata_timeout_sec"])
    print(f"[{level}] {len(todo)} domains to query in {int(np.ceil(len(todo) / batch))} requests")
    for i in range(0, len(todo), batch):
        doms = todo[i:i + batch]
        rec = {"level": level, "domains": doms, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        for attempt in range(int(cv["wikidata_max_retries"]) + 1):
            try:
                r = requests.post(cv["wikidata_endpoint"], data={"query": sparql(doms)}, headers=headers, timeout=timeout)
                rec["http_status"] = r.status_code
                if r.status_code == 200:
                    rec["ok"], rec["bindings"] = True, r.json()["results"]["bindings"]
                    break
                if r.status_code in (429, 500, 502, 503, 504):
                    wait = float(r.headers.get("Retry-After", cv["wikidata_backoff_sec"] * (2 ** attempt)))
                    time.sleep(min(wait, 300))
                    continue
                break
            except requests.RequestException as e:
                rec["error"] = type(e).__name__
                time.sleep(cv["wikidata_backoff_sec"] * (2 ** attempt))
        rec.setdefault("ok", False)
        with log.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        print(f"  batch {i // batch + 1}: ok={rec['ok']} status={rec.get('http_status')} rows={len(rec.get('bindings', []))}")
        time.sleep(cv["wikidata_pause_sec"])


def wikidata_results(dest) -> pd.DataFrame:
    """One row per (level, queried domain, item) with countries by property."""
    rows = []
    log = dest / "wikidata_batches.jsonl"
    if not log.exists():
        return pd.DataFrame(columns=["level", "query_domain", "item", "label", "p17", "p495", "hq17"])
    for line in log.read_text(encoding="utf-8").splitlines():
        r = json.loads(line)
        if not r.get("ok"):
            continue
        for b in r["bindings"]:
            g = lambda k: b.get(k, {}).get("value", "")  # noqa: E731
            rows.append({"level": r["level"], "query_domain": site_domain(g("site")), "item": g("item").rsplit("/", 1)[-1],
                         "label": g("label"), "p17": g("p17"), "p495": g("p495"), "hq17": g("hq17")})
    return pd.DataFrame(rows).drop_duplicates()


def resolve(wd: pd.DataFrame) -> pd.DataFrame:
    """Per queried domain: country by P17, else P495, else HQ country, per item; assigned if one country overall."""
    out = []
    for (level, dom), g in wd.groupby(["level", "query_domain"]):
        per_item = {}
        for item, h in g.groupby("item"):
            for col, src in (("p17", "P17"), ("p495", "P495"), ("hq17", "P159>P17")):
                vals = sorted(set(h[col]) - {""})
                if vals:
                    per_item[item] = (vals, src)
                    break
        countries = sorted({c for v, _ in per_item.values() for c in v})
        out.append({"level": level, "query_domain": dom, "items": ";".join(sorted(set(g["item"]))),
                    "labels": "; ".join(sorted(set(g["label"]) - {""}))[:200],
                    "wd_countries": ";".join(countries),
                    "wd_source": ";".join(sorted({s for _, s in per_item.values()})),
                    "wd_status": "assigned" if len(countries) == 1 else ("ambiguous" if countries else "item_without_country")})
    return pd.DataFrame(out, columns=["level", "query_domain", "items", "labels", "wd_countries", "wd_source", "wd_status"])


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--stage", choices=["wikidata", "report"])
    args = ap.parse_args()
    cfg = load_config()
    cv = cfg["postprocess"]["country_verification"]
    out = project_path(cfg["output_dir"])
    dest = out / cv["output_subdir"]
    dest.mkdir(parents=True, exist_ok=True)
    att, skipped = load_sample(cfg)
    succ = att[att["extract_status"] == "success"]
    t = targets(succ.groupby("domain_key").size().sort_values(ascending=False), cv)
    step2 = t[t["step1"] == ""]
    parent = {d: registrable_domain(d) for d in step2["domain_key"]}
    if args.stage is None:
        b = int(cv["wikidata_batch_domains"])
        print(f"sample successes {len(succ):,}, domains {len(t):,}; step 1 assigns {int((t['step1'] != '').sum()):,} domains "
              f"({int(t.loc[t['step1'] != '', 'articles'].sum()):,} articles)")
        print(f"step 2 targets {len(step2):,} domains ({int(step2['articles'].sum()):,} articles) -> about "
              f"{int(np.ceil(len(step2) / b))} requests, plus up to {int(np.ceil(sum(p != d for d, p in parent.items()) / b))} "
              f"for registrable domains of unmatched subdomains. No request sent (use --stage wikidata).")
        return
    if args.stage == "wikidata":
        run_wikidata(cfg, cv, dest, step2["domain_key"].tolist(), "exact")
        res = resolve(wikidata_results(dest))
        found = set(res.loc[res["level"] == "exact", "query_domain"])
        par = sorted({p for d, p in parent.items() if d not in found and p and p != d})
        run_wikidata(cfg, cv, dest, par, "parent")
        return
    report(cfg, cv, dest, att, skipped, t, parent)


def report(cfg, cv, dest, att, skipped, t, parent) -> None:
    res = resolve(wikidata_results(dest))
    ex = res[res["level"] == "exact"].set_index("query_domain")
    pa = res[res["level"] == "parent"].set_index("query_domain")
    cand = load_candidates(cfg)
    succ = att[att["extract_status"] == "success"].merge(cand[["article_id", "nc_country", "nc_source_name"]], on="article_id")
    succ["nc"] = succ["nc_country"].fillna("").replace({"unknown": ""})
    nc_mode = succ.groupby("domain_key")["nc"].agg(lambda x: x[x != ""].mode().iloc[0] if (x != "").any() else "")
    src_mode = succ.groupby("domain_key")["nc_source_name"].agg(lambda x: x.mode().iloc[0] if len(x.dropna()) else "")

    def step2_of(d: str) -> pd.Series:
        if d in ex.index:
            r = ex.loc[d]
            return pd.Series({"match_level": "exact", **r[["items", "labels", "wd_countries", "wd_source", "wd_status"]].to_dict()})
        p = parent.get(d, "")
        if p in set(cv["wikidata_parent_not_assigned"]):  # hosting platforms / international bodies: the parent's country is not the outlet's
            return pd.Series({"match_level": "parent", "items": "", "labels": p, "wd_countries": "", "wd_source": "",
                              "wd_status": "platform_parent_not_assigned"})
        if p and p != d and p in pa.index:
            r = pa.loc[p]
            return pd.Series({"match_level": "parent", **r[["items", "labels", "wd_countries", "wd_source", "wd_status"]].to_dict()})
        return pd.Series({"match_level": "", "items": "", "labels": "", "wd_countries": "", "wd_source": "", "wd_status": "no_match"})

    generic = set(cv["generic_cctlds"]) | set(cv["non_country_tlds"])
    dom = t.copy()
    dom["generic_cctld"] = dom["tld"].isin(generic)
    s2 = dom.loc[dom["step1"] == "", "domain_key"].apply(step2_of)
    dom = dom.join(s2)
    dom["step2"] = np.where(dom["wd_status"] == "assigned", dom["wd_countries"], "")
    dom["country"] = np.where(dom["step1"] != "", dom["step1"], dom["step2"].fillna(""))
    dom["country_step"] = np.where(dom["step1"] != "", "1_cctld", np.where(dom["country"] != "", "2_wikidata", "unconfirmed"))
    dom["nc_country_mode"] = dom["domain_key"].map(nc_mode).fillna("")
    dom["nc_source_name"] = dom["domain_key"].map(src_mode).fillna("")
    dom.to_csv(dest / "country_domains.csv", index=False, encoding="utf-8-sig")
    n = int(dom["articles"].sum())
    succ["country"] = succ["domain_key"].map(dom.set_index("domain_key")["country"]).fillna("")
    succ["country_step"] = succ["domain_key"].map(dom.set_index("domain_key")["country_step"]).fillna("unconfirmed")

    step_tab = dom.groupby("country_step").agg(domains=("domain_key", "size"), articles=("articles", "sum")).reset_index()
    step_tab["articles_pct"] = (100 * step_tab["articles"] / n).round(2)
    wd_tab = dom[dom["step1"] == ""].groupby(["match_level", "wd_status"], dropna=False).agg(
        domains=("domain_key", "size"), articles=("articles", "sum")).reset_index()

    def agree(df: pd.DataFrame) -> str:
        x = df[(df["nc"] != "") & (df["country"] != "")]
        k = int((x["nc"] == x["country"]).sum())
        return f"{100 * k / len(x):.1f}% ({k:,}/{len(x):,})" if len(x) else "n/a"

    def agree_dom(df: pd.DataFrame) -> str:
        x = df[(df["nc_country_mode"] != "") & (df["country"] != "")]
        k = int((x["nc_country_mode"] == x["country"]).sum())
        return f"{100 * k / len(x):.1f}% ({k:,}/{len(x):,})" if len(x) else "n/a"

    conf = succ[succ["country"] != ""]
    cdist = conf.groupby("country").agg(articles=("article_id", "size"), domains=("domain_key", "nunique")).sort_values(
        "articles", ascending=False)
    cdist["share_of_sample_pct"] = (100 * cdist["articles"] / len(succ)).round(2)
    cdist.to_csv(dest / "country_distribution.csv", encoding="utf-8-sig")
    unconf = dom[dom["country"] == ""].sort_values("articles", ascending=False)
    top_n = int(cv["step3_top_n"])
    unconf.head(top_n)[["domain_key", "articles", "tld", "generic_cctld", "match_level", "wd_status", "wd_countries",
                        "items", "labels", "nc_country_mode", "nc_source_name"]].to_csv(
        dest / "country_step3_manual_top200.csv", index=False, encoding="utf-8-sig")
    mism2 = dom[(dom["country_step"] == "2_wikidata") & (dom["nc_country_mode"] != "") & (dom["nc_country_mode"] != dom["country"])]

    # ---------------- targeted extra collection (calculation only)
    pop = cand[(cand["excluded_by"] == "") & (cand["stratum"] != "")].copy()
    cap = int(round(cfg["sampling"]["domain_cap_share"] * cfg["sampling"]["target_success_total"]))
    dsucc = succ.groupby("domain_key").size()
    tried = set(att["article_id"])
    pop["country"] = pop["domain_key"].map(dom.set_index("domain_key")["country"])
    no_sample = pop["country"].isna()
    pop.loc[no_sample, "country"] = pop.loc[no_sample, "domain_key"].map(lambda d: cctld_country(d, cv)[1])
    pop["country"] = pop["country"].fillna("")
    _, weeks = build_frame(cfg)
    wk_of = {d: w.week_id for w in weeks for d in w.days}
    pop["week_id"] = pop["date"].map(lambda d: wk_of.get(d.isoformat()))
    un = pop[~pop["article_id"].isin(tried)]
    collectable = un[~un["domain_key"].isin(skipped) & ~un["domain_key"].map(lambda d: dsucc.get(d, 0) >= cap)]
    req = att[att["request_sent"].fillna(0).astype(int) == 1].copy()
    req["ok"] = req["extract_status"] == "success"
    req["country"] = req["domain_key"].map(pop.drop_duplicates("domain_key").set_index("domain_key")["country"]).fillna("")
    dr = req.groupby("domain_key")["ok"].agg(["sum", "size"])
    cr = req[req["country"] != ""].groupby("country")["ok"].mean()
    overall = req["ok"].mean()
    mn = int(cv["rate_min_requests_per_domain"])

    def p_of(d: str, c: str) -> float:
        if d in dr.index and dr.at[d, "size"] >= mn:
            return dr.at[d, "sum"] / dr.at[d, "size"]
        return float(cr.get(c, overall))

    collectable = collectable.assign(p=[p_of(d, c) for d, c in zip(collectable["domain_key"], collectable["country"])])
    by_c = collectable[collectable["country"] != ""].groupby("country").agg(
        untried_collectable=("article_id", "size"), expected_successes=("p", "sum"))
    untried_all = un[un["country"] != ""].groupby("country").size()
    cur = succ[succ["country"] != ""].groupby("country").size()
    feas = pd.DataFrame({"current": cur}).join(untried_all.rename("untried_all"), how="outer").join(by_c, how="outer").fillna(0)
    feas["success_rate_used"] = (feas["expected_successes"] / feas["untried_collectable"].replace(0, np.nan)).round(3)
    feas = feas.astype({"current": int, "untried_all": int, "untried_collectable": int})
    feas["expected_successes"] = feas["expected_successes"].round(0).astype(int)
    thr_tabs, add_week = {}, {}
    wq = pd.Series({w.week_id: w.quota for w in weeks})
    for thr in cv["target_min_articles"]:
        f = feas[feas["current"] > 0].copy()
        f = f[f["current"] < thr]
        f["needed"] = thr - f["current"]
        f["can_fill"] = f["expected_successes"] >= f["needed"]
        f["requests_needed_est"] = (f["needed"] / f["success_rate_used"].replace(0, np.nan)).round(0)
        thr_tabs[thr] = f.sort_values("needed", ascending=False)
        # expected weekly placement of the extra successes: proportional to each country's p-weighted untried candidates
        add = pd.Series(0.0, index=wq.index)
        for c, r in f.iterrows():
            g = collectable[collectable["country"] == c]
            if not len(g) or g["p"].sum() == 0:
                continue
            take = min(r["needed"], r["expected_successes"])
            add = add.add(g.groupby("week_id")["p"].sum() / g["p"].sum() * take, fill_value=0)
        add_week[thr] = add
    feas.sort_values("current", ascending=False).to_csv(dest / "country_target_feasibility.csv", encoding="utf-8-sig")

    base_w = succ.groupby("week_id").size().reindex(wq.index).fillna(0)
    wk_cmp = pd.DataFrame({"stratum": [w.stratum for w in weeks], "now": base_w.astype(int)}, index=wq.index)
    for thr, add in add_week.items():
        wk_cmp[f"add_{thr}"] = add.reindex(wq.index).fillna(0).round(0).astype(int)
        wk_cmp[f"share_now_pct"] = (100 * wk_cmp["now"] / wk_cmp["now"].sum()).round(2)
        tot = wk_cmp["now"] + wk_cmp[f"add_{thr}"]
        wk_cmp[f"share_{thr}_pct"] = (100 * tot / tot.sum()).round(2)
    wk_cmp.to_csv(dest / "country_target_weeks.csv", encoding="utf-8-sig")

    cov_un = un.assign(known=un["country"] != "")
    L = ["# 국가 확정 결과 (언론사 소재국, 1단계 ccTLD + 2단계 Wikidata)", "",
         f"- 생성(UTC): {datetime.now(timezone.utc).isoformat(timespec='seconds')} · 최종 표본 성공 {len(succ):,}건, 도메인 {len(dom):,}개",
         "", "## 1. 단계별 확정", "", md(step_tab), "",
         f"- 확정 기사 비율 **{100 * len(conf) / len(succ):.1f}%**, 미확인 **{100 * (1 - len(conf) / len(succ)):.1f}%**",
         "", "### 2단계 Wikidata 대조 결과 (1단계 미배정 도메인)", "", md(wd_tab), "",
         "- exact = 도메인 그대로 일치, parent = 서브도메인이라 등록 도메인으로 일치(모회사·포털 국가일 수 있어 검토 권장). "
         "ambiguous = 일치 항목의 국가가 여러 개(배정 안 함), item_without_country = 항목은 있으나 국가 속성 없음, "
         f"platform_parent_not_assigned = 등록 도메인이 블로그·뉴스레터 호스팅 플랫폼이나 국제기구라 배정 안 함({', '.join(cv['wikidata_parent_not_assigned'])})", "",
         "parent로 배정된 도메인의 등록 도메인 상위:", "",
         md(dom[(dom["match_level"] == "parent") & (dom["wd_status"] == "assigned")]
            .assign(parent=lambda x: x["domain_key"].map(parent))
            .groupby(["parent", "country"]).agg(subdomains=("domain_key", "size"), articles=("articles", "sum"))
            .sort_values("articles", ascending=False).head(15).reset_index()), "",
         "## 2. nc_country와의 일치율 (nc_country가 unknown·빈 값이 아닌 경우)", "",
         f"- 1단계(ccTLD): 기사 기준 {agree(succ[succ['country_step'] == '1_cctld'])}, 도메인 기준 "
         f"{agree_dom(dom[dom['country_step'] == '1_cctld'])} — nc_country 일부가 TLD에서 나온 값이라 과대평가됨",
         f"- 2단계(Wikidata): 기사 기준 {agree(succ[succ['country_step'] == '2_wikidata'])}, 도메인 기준 "
         f"{agree_dom(dom[dom['country_step'] == '2_wikidata'])}", "",
         "2단계 배정과 nc_country 최빈값이 다른 도메인 (기사 수 상위 20):", "",
         md(mism2.head(20)[["domain_key", "articles", "country", "match_level", "labels", "nc_country_mode", "nc_source_name"]]), "",
         f"## 3. 확정 국가별 기사 수 (상위 {cv['top_countries_n']}개국, 확정 {cdist.shape[0]}개국)", "",
         md(cdist.head(int(cv["top_countries_n"])).reset_index()), "",
         f"## 4. 3단계 수작업 확인용: 미확인 도메인 상위 {top_n}개 → `country/country_step3_manual_top200.csv`", "",
         f"- 미확인 도메인 {len(unconf):,}개, 기사 {int(unconf['articles'].sum()):,}건. 상위 {top_n}개가 표본의 "
         f"{100 * unconf['articles'].head(top_n).sum() / n:.1f}% 차지", "",
         md(unconf.head(25)[["domain_key", "articles", "tld", "generic_cctld", "wd_status", "wd_countries", "nc_country_mode",
                             "nc_source_name"]]), "",
         "## 5. 국가별 표적 추가 수집 가능성 (계산만, 실행 안 함)", "",
         f"- 아직 시도하지 않은 후보 {len(un):,}건 중 국가를 아는 후보: {int(cov_un['known'].sum()):,}건 "
         f"({100 * cov_un['known'].mean():.1f}%). 국가는 표본 도메인이면 1·2단계 결과, 표본에 없는 도메인이면 ccTLD만으로 정함"
         "(Wikidata는 표본 도메인만 조회했으므로 .com 등 표본 밖 도메인의 후보는 국가 미상으로 빠짐)",
         f"- 수집 가능 후보 = 미시도 후보 중 자동 건너뛴 도메인({len(skipped)}개)·상한({cap}건) 도달 도메인 제외",
         f"- 예상 성공 = 후보마다 그 도메인의 실제 요청 대비 성공률(요청 {mn}건 이상일 때), 없으면 그 나라 평균({100 * overall:.1f}% 전체 평균 대체)을 더한 값", ""]
    for thr in cv["target_min_articles"]:
        f = thr_tabs[thr]
        L += [f"### 나라별 최소 {thr}건 기준: 못 미치는 나라 {len(f)}개, 필요한 추가 성공 {int(f['needed'].sum()):,}건, "
              f"남은 후보로 채울 수 있는 나라 {int(f['can_fill'].sum())}개 (기대 추가 {int(np.minimum(f['needed'], f['expected_successes']).sum()):,}건)", "",
              md(f.reset_index(names="country")[["country", "current", "needed", "untried_collectable", "expected_successes",
                                                 "success_rate_used", "requests_needed_est", "can_fill"]]), "",
              f"- 이렇게 추가하면 전체 {len(succ):,} → 약 **{len(succ) + int(add_week[thr].sum()):,}건**"
              f"(목표 50,000 초과분은 국가 표적분). 층별 추가: "
              + str({k: int(v) for k, v in add_week[thr].groupby(lambda w: w.rsplit('_w', 1)[0]).sum().round(0).items()}), ""]
    chg = wk_cmp.assign(**{f"diff_{thr}_pp": (wk_cmp[f"share_{thr}_pct"] - wk_cmp["share_now_pct"]).round(2)
                           for thr in cv["target_min_articles"]})
    L += ["### 주별 분포 변화 (추가분을 각 나라 수집 가능 후보의 주별 분포 × 성공률에 비례해 배치한 기대값)", "",
          md(chg.reset_index(names="week_id")), "",
          "CSV: `country/country_domains.csv`, `country_distribution.csv`, `country_target_feasibility.csv`, `country_target_weeks.csv`", ""]
    (dest / "COUNTRY_REPORT.md").write_text("\n".join(L), encoding="utf-8")
    print("\n".join(L))


if __name__ == "__main__":
    main()
