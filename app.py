"""Operator web UI (Streamlit) for the DealDesk AI workbench.

Run:  streamlit run app.py

Reads the synthetic demo only. Every view is built from a fresh sandbox database in output/, so
nothing here changes the committed data. The CRM is the local sandbox.
"""

from __future__ import annotations

from pathlib import Path

import streamlit as st

from src import try_it
from src import workbench_view as wv
from src.commercial_engine import load_config

REPO = Path(__file__).resolve().parent
SCENARIO_LABELS = {
    "intake": "Demo sandbox: all deals intaken as-is",
    "amended": "Demo sandbox: Signature amended after approval (re-approval needed)",
}

st.set_page_config(page_title="DealDesk AI Workbench (demo)", layout="wide")


@st.cache_data(show_spinner="Building demo sandbox ...")
def load(scenario: str) -> dict:
    return wv.build(REPO / "output" / f"ui_{scenario}.db", scenario, REPO)


CONFIG = load_config(REPO / "config")


def render_try() -> None:
    st.header("Try it yourself")
    st.caption(wv.DEMO_NOTICE)
    st.markdown(
        "**1. Pick a synthetic deal.** **2. Change its order form, partner agreement or CRM values.** "
        "**3. Run it.** You get the intake gate, the concession waterfall, the approval route and counter-offers. "
        "Nothing is saved, and extraction is a deterministic rule set: text it does not recognize is flagged, never guessed."
    )
    deals = try_it.sample_deals()
    st.session_state.setdefault("try_version", 0)
    v = st.session_state["try_version"]
    left, right = st.columns([3, 1])
    with left:
        deal_id = st.selectbox("Synthetic deal", list(deals), key=f"try_deal_{v}")
    with right:
        st.write("")
        if st.button("Reset to sample text", key="try_reset"):
            st.session_state["try_version"] = v + 1
            st.rerun()
    texts = try_it.sample_texts(deal_id)
    c1, c2 = st.columns(2)
    with c1:
        headline = st.text_input("CRM headline discount (%)", value=deals[deal_id]["headline_discount_pct"],
                                 key=f"try_h_{deal_id}_{v}")
    with c2:
        list_value = st.text_input("CRM list value (USD)", value=deals[deal_id]["list_value_usd"],
                                   key=f"try_lv_{deal_id}_{v}")
    with st.expander("Order form text", expanded=True):
        order = st.text_area("Order form", value=texts["order_form"], height=240,
                             key=f"try_of_{deal_id}_{v}", label_visibility="collapsed")
    with st.expander("Partner agreement text (optional)"):
        partner = st.text_area("Partner agreement", value=texts["partner_agreement"], height=110,
                               key=f"try_pa_{deal_id}_{v}", label_visibility="collapsed")
    with st.expander("Ideas to try"):
        st.markdown(
            "- Change `Headline Discount: 15.00%` in the order form: the gate blocks until the CRM value matches. "
            "Change the CRM headline too and the routing moves.\n"
            "- Add a sentence such as `The supplier will credit back the first quarter.`: it is blocked as an unpriced concession.\n"
            "- Delete the `Paid Schedule` lines: the deal is blocked for missing data.\n"
            "- Turn `Months 10-12` into `100% of monthly fee` but keep the complimentary wording: the schedule contradicts itself and is blocked."
        )
    if not st.button("Run intake and engine", type="primary", key=f"try_run_{v}"):
        return
    try:
        res = try_it.run_trial(deal_id, order, partner, CONFIG,
                               crm_overrides={"headline_discount_pct": headline.strip(),
                                              "list_value_usd": list_value.strip()})
    except Exception as exc:  # user-edited input may be malformed; show the reason instead of crashing
        st.error(f"The edited input could not be processed: {exc}")
        return

    st.divider()
    if res["intake_status"] == "OK":
        st.success("Intake OK: every document reconciles with the CRM record.")
    else:
        st.error(f"{res['intake_status']}: " + "; ".join(res["missing"] + res["mismatches"]))
    for note in res["notes"]:
        st.caption("Assumption: " + note)
    if "layers" not in res:
        return

    lay = res["layers"]
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Effective discount", f"{lay['D_effective_discount_pct']}%")
    m2.metric("Realized revenue (USD)", lay["C_realized_revenue"])
    m3.metric("Contribution margin", f"{lay['F_deal_contribution_margin_pct']}%")
    m4.metric("Approval tier", res["tier"])
    st.write(f"Legal track (independent): **{res['legal_status']}**")
    with st.expander("Concession waterfall (layers A-F)", expanded=True):
        st.table([{"layer": k, "value": v} for k, v in lay.items()])
    with st.expander("Routing triggers"):
        st.json(res["triggers"], expanded=False)
    if res["records"]:
        with st.expander("Extracted fields with source"):
            st.dataframe(res["records"], width="stretch", hide_index=True)
    offers = res["offers"]
    st.subheader("Counter-offers within current constraints")
    if offers["status"] == "OK":
        for o in offers["items"]:
            with st.expander(f"{o['id']}: headline {o['headline_pct']}%, {o['free_months']} free month(s), route {o['route']}"):
                st.table([{"change": k, "before -> after / delta": v} for k, v in o["deltas"].items()])
    elif offers["already_within_target"]:
        st.info("The deal already routes within the target tier; no counter-offer needed.")
    else:
        st.warning(offers["status"])
    st.caption("Not searched: " + " | ".join(offers["not_modeled"]))


def main() -> None:
    st.title("DealDesk AI Workbench")
    st.caption(wv.DEMO_NOTICE)
    view = st.sidebar.radio("View", ["Try it yourself", "Operator sandbox"])
    if view == "Try it yourself":
        render_try()
        return
    st.subheader("Operator view (recorded sandbox run)")

    scenario = st.sidebar.radio("Demo sandbox", list(SCENARIO_LABELS), format_func=SCENARIO_LABELS.get)
    if st.sidebar.button("Rebuild sandbox"):
        load.clear()
    data = load(scenario)

    st.sidebar.markdown("**Audit chain**")
    a = data["audit"]
    st.sidebar.write("OK" if a["ok"] else f"BROKEN at seq {a['first_bad_seq']}: {a['reason']}")
    st.sidebar.write(f"{a['event_count']} events, last hash `{a['last_hash'][:16]}...`")
    st.sidebar.markdown("**CRM sync (sandbox)**")
    st.sidebar.write(f"{data['crm_sync']['sandbox_records']} record(s)")

    left, right = st.columns([1, 2])
    with left:
        st.subheader("Deal queue")
        st.dataframe(data["queue"], width="stretch", hide_index=True)
        deal_id = st.selectbox("Deal", [q["deal_id"] for q in data["queue"]])

    d = data["deals"][deal_id]
    with right:
        st.subheader(f"{deal_id}: {d['status']}")
        st.caption(f"version_hash: {d['version_hash'] or 'n/a'}")
        if d["blocking"] or d["missing"] or d["mismatches"]:
            st.error("Blocked: " + "; ".join(d["blocking"] + d["missing"] + d["mismatches"]))

        tabs = st.tabs(["Commercial terms diff", "Concession waterfall", "Counter-offers",
                        "Approval gate", "Version history", "CRM sync"])

        with tabs[0]:
            st.markdown("CRM value vs. value extracted from documents. Each extracted value carries its verbatim source line.")
            st.json(d["crm"], expanded=False)
            if d["terms"]:
                st.markdown("**Commercial terms used by the engine**")
                st.table([{"term": k, "value": str(v)} for k, v in d["terms"].items()])
            else:
                st.info("No commercial terms: intake is blocked.")
            if d["notes"]:
                st.caption("Intake notes (assumptions and prototype defaults): " + " | ".join(d["notes"]))
            st.dataframe(d["records"], width="stretch", hide_index=True)

        with tabs[1]:
            st.table([{"layer": k, "value": v} for k, v in d["layers"].items()])
            st.write("Routing triggers:", d["triggers"])

        with tabs[2]:
            offers = d["offers"]
            st.write(f"Search status: `{offers['status']}`")
            if offers["status"] == "OK":
                for o in offers["items"]:
                    with st.expander(f"{o['id']}: headline {o['headline_pct']}%, {o['free_months']} free month(s) left, route {', '.join(o['approval_roles'])}"):
                        st.table([{"change": k, "before -> after / delta": v} for k, v in o["deltas"].items()])
            elif offers["status"] == "NO_FEASIBLE_OPTION_WITHIN_CURRENT_CONSTRAINTS":
                st.warning(offers["status"])
            elif offers["status"] == "ALREADY_WITHIN_TARGET":
                st.info("The deal already routes within the target tier; no counter-offer needed.")
            st.caption("Not searched: " + " | ".join(offers["not_modeled"]))

        with tabs[3]:
            fin = d["approval_gate"]["financial_track"]
            st.write(f"Financial track: required tier **{fin['required_tier']}**")
            st.write("Eligible approvers:", fin["eligible_approvers"] or "none")
            if fin["reapproval_required"]:
                st.warning("Re-approval required: the previous approval was invalidated by an amendment.")
            legal = d["approval_gate"]["legal_track"]
            st.write(f"Legal track (independent): **{legal['status']}**. {legal['note']}")

        with tabs[4]:
            st.dataframe(d["history"], width="stretch", hide_index=True)

        with tabs[5]:
            st.write(d["sync"] or "No sandbox record for this deal.")


if __name__ == "__main__":
    main()
