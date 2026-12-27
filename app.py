import pandas as pd
import streamlit as st
from google.cloud import bigquery
from google.oauth2 import service_account

PROJECT = "de-practice-518608"

st.set_page_config(page_title="Site Metrics", layout="wide")
st.title("Daily Site Metrics (January 2021)")


@st.cache_resource
def get_client():
    try:
        info = dict(st.secrets["gcp_service_account"])
    except (KeyError, FileNotFoundError):
        # Local run without secrets: use your own gcloud login
        return bigquery.Client(project=PROJECT)
    credentials = service_account.Credentials.from_service_account_info(info)
    return bigquery.Client(project=PROJECT, credentials=credentials)


@st.cache_data(ttl=3600)
def run_query(sql, dates=()):
    params = [
        bigquery.ScalarQueryParameter(f"d{i}", "DATE", d)
        for i, d in enumerate(dates)
    ]
    config = bigquery.QueryJobConfig(query_parameters=params)
    return get_client().query(sql, job_config=config).to_dataframe()


df = run_query(
    f"select * from `{PROJECT}.dbt_production.daily_site_metrics` order by event_date"
)
df["event_date"] = pd.to_datetime(df["event_date"]).dt.date
daily = df.set_index("event_date")

inr = run_query(
    f"select * from `{PROJECT}.dbt_production.daily_revenue_inr` order by event_date"
)
inr["event_date"] = pd.to_datetime(inr["event_date"]).dt.date

overview, rca = st.tabs(["Overview", "Root cause analysis"])

with overview:
    c1, c2, c3 = st.columns(3)
    c1.metric("Sessions", f"{df['sessions'].sum():,}")
    c2.metric("Orders", f"{df['orders'].sum():,}")
    c3.metric("Revenue (USD)", f"${df['revenue_usd'].sum():,.0f}")

    st.subheader("Daily sessions")
    st.line_chart(daily["sessions"])
    st.subheader("Daily revenue (USD)")
    st.bar_chart(daily["revenue_usd"])
    st.subheader("Daily revenue (INR)")
    st.metric("January revenue (INR)", f"\u20b9{inr['revenue_inr'].sum():,.0f}")
    st.bar_chart(inr.set_index("event_date")["revenue_inr"])
    st.caption(
        "ECB reference rates via the Frankfurter API. "
        "Days without a rate use the last available one."
    )
    st.subheader("Conversion rate (%)")
    st.line_chart(daily["conversion_rate_pct"])
    st.subheader("Data")
    st.dataframe(df, hide_index=True)

with rca:
    days = list(daily.index)
    # Default: the day with the biggest drop from the day before
    worst = daily["revenue_usd"].diff().idxmin()
    day = st.selectbox("Day to investigate", days[1:], index=days[1:].index(worst))
    prev = days[days.index(day) - 1]

    now, before = daily.loc[day], daily.loc[prev]
    s0, s1 = before["sessions"], now["sessions"]
    o0, o1 = before["orders"], now["orders"]
    r0, r1 = before["revenue_usd"], now["revenue_usd"]

    if min(s0, s1, o0, o1) == 0:
        st.warning("One of these days has no sessions or orders to compare.")
        st.stop()

    conv0, conv1 = o0 / s0, o1 / s1
    aov0, aov1 = r0 / o0, r1 / o1

    st.subheader(f"{day:%d %b} compared with {prev:%d %b}")
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Revenue", f"${r1:,.0f}", f"{r1 / r0 - 1:+.0%}")
    c2.metric("Sessions", f"{s1:,.0f}", f"{s1 / s0 - 1:+.0%}")
    c3.metric("Orders per 100 sessions", f"{conv1 * 100:.2f}", f"{conv1 / conv0 - 1:+.0%}")
    c4.metric("Average order value", f"${aov1:,.2f}", f"{aov1 / aov0 - 1:+.0%}")

    week_ago = day - pd.Timedelta(days=7)
    if week_ago in daily.index:
        r_week = daily.loc[week_ago, "revenue_usd"]
        if r_week:
            st.info(
                f"Same weekday last week ({week_ago:%d %b}): ${r_week:,.0f}. "
                f"{day:%d %b} is {r1 / r_week - 1:+.0%} against it."
            )

    st.subheader("What caused the change (USD)")
    effects = pd.DataFrame(
        {
            "Factor": ["Traffic", "Conversion", "Order value"],
            "Revenue effect": [
                (s1 - s0) * conv0 * aov0,
                s1 * (conv1 - conv0) * aov0,
                o1 * (aov1 - aov0),
            ],
        }
    )
    st.bar_chart(effects, x="Factor", y="Revenue effect")

    st.subheader("Funnel (sessions reaching each step)")
    funnel = run_query(
        f"""
        with s as (
          select event_date, event_name,
                 concat(user_id, '-', cast(session_id as string)) as sid
          from `{PROJECT}.dbt_staging.stg_events`
          where event_date in (@d0, @d1)
        )
        select
          event_date,
          count(distinct sid) as `1 Sessions`,
          count(distinct if(event_name = 'view_item', sid, null)) as `2 Viewed item`,
          count(distinct if(event_name = 'add_to_cart', sid, null)) as `3 Added to cart`,
          count(distinct if(event_name = 'begin_checkout', sid, null)) as `4 Checkout`,
          count(distinct if(event_name = 'purchase', sid, null)) as `5 Purchased`
        from s
        group by event_date
        order by event_date
        """,
        (prev, day),
    )
    funnel["event_date"] = funnel["event_date"].astype(str)
    st.dataframe(funnel.set_index("event_date").T)

    st.subheader("Products with the biggest fall in buyers")
    products = run_query(
        f"""
        select
          i.item_name,
          count(distinct if(event_date = format_date('%Y%m%d', @d0), user_pseudo_id, null)) as buyers_before,
          count(distinct if(event_date = format_date('%Y%m%d', @d1), user_pseudo_id, null)) as buyers_after
        from `{PROJECT}.raw.ga4_events`, unnest(items) as i
        where event_name = 'purchase'
          and event_date in (format_date('%Y%m%d', @d0), format_date('%Y%m%d', @d1))
        group by i.item_name
        order by buyers_before - buyers_after desc
        limit 10
        """,
        (prev, day),
    )
    st.dataframe(products, hide_index=True)

    if day == worst:
        st.subheader("Still unknown")
        st.write(
            f"The data shows where {prev:%d %b} and {day:%d %b} differ, not why. "
            "Check for a promotion, email or campaign on those days."
        )