"""Modern interactive ECharts charts in the GrainHR warm bakery palette."""

import streamlit as st

SERIES = ["#B88228", "#2E7D5B", "#2F5D9E", "#C85A32", "#5C564E", "#8B5CF6"]
STATUS = {
    "ok": "#2E7D5B",
    "warn": "#D98E04",
    "bad": "#C0392B",
    "info": "#2F5D9E",
    "muted": "#8A8A8A",
}


def attendance_ring(on_time, late, absent, height=235):
    """Donut chart with center on-time percentage for today's attendance."""
    total = int(on_time) + int(late) + int(absent)
    pct = round(int(on_time) / total * 100) if total else 0
    data = [
        {"name": "準時", "value": int(on_time), "itemStyle": {"color": STATUS["ok"]}},
        {"name": "遲到", "value": int(late), "itemStyle": {"color": STATUS["warn"]}},
        {"name": "缺勤", "value": int(absent), "itemStyle": {"color": STATUS["bad"]}},
    ]
    option = {
        "tooltip": {"trigger": "item", "formatter": "{b}: {c} 人 ({d}%)"},
        "legend": {
            "bottom": 0,
            "icon": "circle",
            "itemWidth": 10,
            "itemHeight": 10,
            "textStyle": {"color": "#5C564E", "fontSize": 12},
        },
        "title": {
            "text": f"{pct}%",
            "subtext": f"準時 ({int(on_time)}/{total})",
            "left": "center",
            "top": "34%",
            "textStyle": {"fontSize": 26, "fontWeight": 700, "color": "#23201C"},
            "subtextStyle": {"fontSize": 12, "color": "#70685D"},
            "itemGap": 4,
        },
        "series": [
            {
                "name": "今日出勤",
                "type": "pie",
                "radius": ["56%", "78%"],
                "center": ["50%", "44%"],
                "avoidLabelOverlap": True,
                "itemStyle": {"borderRadius": 6, "borderColor": "#FFFFFF", "borderWidth": 2},
                "label": {"show": False},
                "emphasis": {"scale": True, "scaleSize": 5},
                "data": data,
            }
        ],
    }
    st.echarts_chart(
        option,
        height=height,
        alt=f"今日出勤分佈：準時 {on_time} 人，遲到 {late} 人，缺勤 {absent} 人",
    )


def shop_attendance_bars(frame, height=None):
    """Horizontal stacked bar chart of on-time / late / absent per location."""
    if frame is None or frame.empty:
        return
    if height is None:
        height = max(260, len(frame) * 28 + 56)
    option = {
        "tooltip": {"trigger": "axis", "axisPointer": {"type": "shadow"}},
        "legend": {
            "bottom": 0,
            "icon": "circle",
            "itemWidth": 9,
            "itemHeight": 9,
            "textStyle": {"color": "#5C564E", "fontSize": 12},
        },
        "grid": {"left": 8, "right": 18, "top": 8, "bottom": 34, "containLabel": True},
        "dataset": {"source": frame},
        "xAxis": {"type": "value", "minInterval": 1, "splitLine": {"lineStyle": {"color": "#EFEAE2"}}},
        "yAxis": {
            "type": "category",
            "inverse": True,
            "axisLine": {"show": False},
            "axisTick": {"show": False},
            "axisLabel": {"interval": 0, "color": "#3D3831", "fontSize": 12},
        },
        "series": [
            {
                "name": "準時", "type": "bar", "stack": "day", "barMaxWidth": 16,
                "encode": {"x": "準時", "y": "地點"},
                "itemStyle": {"color": STATUS["ok"]},
            },
            {
                "name": "遲到", "type": "bar", "stack": "day", "barMaxWidth": 16,
                "encode": {"x": "遲到", "y": "地點"},
                "itemStyle": {"color": STATUS["warn"]},
            },
            {
                "name": "缺勤", "type": "bar", "stack": "day", "barMaxWidth": 16,
                "encode": {"x": "缺勤", "y": "地點"},
                "itemStyle": {"color": STATUS["bad"], "borderRadius": [0, 4, 4, 0]},
            },
        ],
    }
    st.echarts_chart(option, height=height, alt="各地點今日準時、遲到及缺勤人數")


def payroll_breakdown_bars(frame, height=270):
    """Stacked payroll cost breakdown by book (Salary, OT/Bonus, Allowance, Employer MPF)."""
    if frame is None or frame.empty:
        return
    option = {
        "tooltip": {"trigger": "axis", "axisPointer": {"type": "shadow"}, "valueFormatter": "dollar"},
        "legend": {
            "bottom": 0,
            "icon": "roundRect",
            "itemWidth": 12,
            "itemHeight": 8,
            "textStyle": {"color": "#5C564E", "fontSize": 12},
        },
        "grid": {"left": 10, "right": 16, "top": 18, "bottom": 38, "containLabel": True},
        "dataset": {"source": frame},
        "xAxis": {
            "type": "category",
            "axisLine": {"lineStyle": {"color": "#E6DFD5"}},
            "axisTick": {"show": False},
            "axisLabel": {"color": "#23201C", "fontSize": 12.5, "fontWeight": 600},
        },
        "yAxis": {
            "type": "value",
            "splitLine": {"lineStyle": {"color": "#EFEAE2"}},
            "axisLabel": {"color": "#70685D"},
        },
        "series": [
            {
                "name": "淨薪金", "type": "bar", "stack": "cost", "barMaxWidth": 48,
                "encode": {"x": "糧單", "y": "淨薪金"},
                "itemStyle": {"color": "#B88228"},
            },
            {
                "name": "津貼", "type": "bar", "stack": "cost", "barMaxWidth": 48,
                "encode": {"x": "糧單", "y": "津貼"},
                "itemStyle": {"color": "#2E7D5B"},
            },
            {
                "name": "強積金(僱員+僱主)", "type": "bar", "stack": "cost", "barMaxWidth": 48,
                "encode": {"x": "糧單", "y": "強積金"},
                "itemStyle": {"color": "#2F5D9E", "borderRadius": [6, 6, 0, 0]},
            },
        ],
    }
    st.echarts_chart(option, height=height, alt="各糧單本月薪金、津貼及強積金支出分佈")


def lateness_group_bars(frame, height=230):
    """Horizontal bar chart comparing late minutes across departments/groups."""
    if frame is None or frame.empty:
        return
    option = {
        "tooltip": {"trigger": "axis", "axisPointer": {"type": "shadow"}},
        "legend": {
            "bottom": 0,
            "icon": "circle",
            "itemWidth": 9,
            "itemHeight": 9,
            "textStyle": {"color": "#5C564E", "fontSize": 12},
        },
        "grid": {"left": 8, "right": 18, "top": 12, "bottom": 34, "containLabel": True},
        "dataset": {"source": frame},
        "xAxis": {"type": "value", "splitLine": {"lineStyle": {"color": "#EFEAE2"}}},
        "yAxis": {
            "type": "category",
            "inverse": True,
            "axisLine": {"show": False},
            "axisTick": {"show": False},
            "axisLabel": {"interval": 0, "color": "#3D3831", "fontSize": 12},
        },
        "series": [
            {
                "name": "遲到總分鐘", "type": "bar", "barMaxWidth": 18,
                "encode": {"x": "遲到分鐘", "y": "組別"},
                "itemStyle": {"color": "#C85A32", "borderRadius": [0, 4, 4, 0]},
                "label": {"show": True, "position": "right", "color": "#70685D", "fontSize": 11},
            },
        ],
    }
    st.echarts_chart(option, height=height, alt="各組別本月遲到總分鐘比較")


# Legacy Altair helpers kept for backwards compatibility
def chart(spec):
    return spec.configure(background="transparent").configure_axis(
        grid=False, labelColor="#6B6B6B", titleColor="#3A3A3A", labelFont="Noto Sans TC",
    ).configure_legend(labelColor="#3A3A3A", title=None).configure_view(strokeWidth=0)


def doughnut(frame, name, value, title, colors=None):
    import altair as alt

    spec = alt.Chart(frame).mark_arc(innerRadius=48).encode(
        theta=alt.Theta(value, type="quantitative"),
        color=alt.Color(
            name, type="nominal",
            scale=alt.Scale(range=colors or SERIES),
            legend=alt.Legend(orient="bottom"),
        ),
        tooltip=[name, value],
    ).properties(height=210, title=title)
    return chart(spec)


def bars(frame, x, y, color=None, title=""):
    import altair as alt

    encoding = {"x": alt.X(x, type="nominal", title=None), "y": alt.Y(y, type="quantitative", title=None)}
    if color:
        encoding["color"] = alt.Color(color, type="nominal", scale=alt.Scale(range=SERIES))
    spec = alt.Chart(frame).mark_bar(cornerRadiusEnd=4).encode(**encoding).properties(height=200, title=title)
    return chart(spec)
