"""Inline SVG charts for a no-JavaScript, strict-CSP dashboard.

Specs follow the dataviz method: one measure per chart and one axis, 2px
lines, a 10% wash for the peak band, 1px solid recessive gridlines, a 2px
surface ring on end markers, text in text tokens (never series colour), a
table view for every chart, and per-bucket hit areas with native ``<title>``
tooltips so values are reachable on hover and keyboard focus without script.
Presentation uses SVG attributes and CSS classes only (no inline styles).
"""
import datetime as dt
import html
import math

GiB = 1024 ** 3
MiB = 1024 ** 2


def esc(value):
    return html.escape(str(value if value is not None else ''), quote=True)


def size(value, digits=1):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return '—'
    if abs(value) >= GiB:
        return f'{value / GiB:.{digits}f} GiB'
    if abs(value) >= MiB:
        return f'{value / MiB:.0f} MiB'
    return f'{value / 1024:.0f} KiB'


def rate(value):
    if not isinstance(value, (int, float)):
        return '—'
    for unit, scale in (('MB/s', 1e6), ('kB/s', 1e3)):
        if value >= scale:
            return f'{value / scale:.1f} {unit}'
    return f'{value:.0f} B/s'


def percent(value):
    return f'{value:.0f}%' if isinstance(value, (int, float)) else '—'


def clean_ceiling(value):
    """Round an axis maximum up to 1, 2 or 5 times a power of ten."""
    if value <= 0:
        return 1
    power = 10 ** math.floor(math.log10(value))
    for step in (1, 2, 2.5, 5, 10):
        if value <= step * power:
            return step * power
    return 10 * power


def stamp(epoch, seconds):
    moment = dt.datetime.fromtimestamp(epoch, dt.timezone.utc)
    return moment.strftime('%b %d %H:%M UTC' if seconds <= 2 * 86400 else '%b %d')


def ago(seconds):
    if seconds >= 2 * 86400:
        return f'{round(seconds / 86400)} days ago'
    return f'{round(seconds / 3600)} hours ago' if seconds >= 3600 else f'{round(seconds / 60)} minutes ago'


def area_chart(chart_id, title, rows, seconds, kind='percent', limit=None, capacity=None):
    """Average line with a peak wash. ``rows`` is [(bucket, avg, peak)].

    The plot stretches to its container (preserveAspectRatio="none") while
    strokes stay 2px (non-scaling-stroke) and the end marker stays round (a
    zero-length round-capped line). Axis text is HTML at fixed positions, so
    it never scales down on a phone and needs no inline styles.
    """
    fmt = {'percent': percent, 'bytes': size, 'rate': rate}[kind]
    if not rows:
        return (f'<figure class="chart chart-empty"><figcaption><h3>{esc(title)}</h3></figcaption>'
                '<p>No samples yet. The agent reports every minute once it is enrolled.</p></figure>')
    width, height = 1000.0, 300.0
    start = rows[0][0]
    end = max(rows[-1][0], start + 1)
    highest = max(max(peak for _, _, peak in rows), limit or 0)
    if kind == 'percent':
        top_value = 100
    elif capacity and capacity >= highest:
        top_value = capacity  # Plot against the real total so headroom reads honestly.
    elif kind == 'bytes':
        top_value = clean_ceiling(highest * 1.05 / GiB) * GiB if highest >= GiB else clean_ceiling(highest * 1.05 / MiB) * MiB
    else:
        top_value = clean_ceiling(highest * 1.05)
    x = lambda at: (at - start) / (end - start) * width
    y = lambda value: height - (min(max(value, 0), top_value) / top_value) * height
    stroke = 'vector-effect="non-scaling-stroke"'
    grid = ''.join(f'<line class="grid" x1="0" x2="{width}" y1="{y(top_value * step):.1f}" y2="{y(top_value * step):.1f}" {stroke}/>'
                   for step in (0.5, 1))
    peak = ' '.join(f'{x(at):.1f},{y(value):.1f}' for at, _, value in rows)
    wash = f'<polygon class="wash" points="0,{height} {peak} {x(rows[-1][0]):.1f},{height}"/>'
    line = '<polyline class="series" ' + stroke + ' points="' + ' '.join(f'{x(at):.1f},{y(value):.1f}' for at, value, _ in rows) + '"/>'
    marks = ''
    if limit:
        marks = f'<line class="limit" x1="0" x2="{width}" y1="{y(limit):.1f}" y2="{y(limit):.1f}" {stroke}/>'
    last_at, last_avg, _ = rows[-1]
    dot = (f'<line class="dot-ring" x1="{x(last_at):.1f}" y1="{y(last_avg):.1f}" x2="{x(last_at):.1f}" y2="{y(last_avg):.1f}" {stroke}/>'
           f'<line class="dot" x1="{x(last_at):.1f}" y1="{y(last_avg):.1f}" x2="{x(last_at):.1f}" y2="{y(last_avg):.1f}" {stroke}/>')
    step = width / max(1, len(rows))
    hits = ''.join(
        f'<rect class="hit" x="{max(0, x(at) - step / 2):.1f}" y="0" width="{step:.1f}" height="{height}">'
        f'<title>{esc(stamp(at, seconds))}: average {esc(fmt(avg))}, peak {esc(fmt(value))}</title></rect>'
        for at, avg, value in rows)
    overall_peak = max(rows, key=lambda row: row[2])
    summary = (f'Latest average {fmt(last_avg)}. Peak {fmt(overall_peak[2])} at {stamp(overall_peak[0], seconds)}. '
               f'Mean {fmt(sum(row[1] for row in rows) / len(rows))}.')
    table = ''.join(f'<tr><td>{esc(stamp(at, seconds))}</td><td>{esc(fmt(avg))}</td><td>{esc(fmt(value))}</td></tr>'
                    for at, avg, value in rows[::-1])
    legend = '<li><span class="key key-line"></span>Average</li><li><span class="key key-wash"></span>Peak</li>'
    if limit:
        legend += f'<li><span class="key key-limit"></span>Limit {esc(fmt(limit))}</li>'
    return f'''<figure class="chart" id="{esc(chart_id)}">
      <figcaption><h3>{esc(title)}</h3><p class="chart-now"><strong>{esc(fmt(last_avg))}</strong> now, peak {esc(fmt(overall_peak[2]))}</p></figcaption>
      <div class="plot"><span class="y-label y-top">{esc(fmt(top_value))}</span><span class="y-label y-mid">{esc(fmt(top_value / 2))}</span>
      <svg viewBox="0 0 {width:.0f} {height:.0f}" preserveAspectRatio="none" role="img" aria-labelledby="{esc(chart_id)}-t {esc(chart_id)}-d">
      <title id="{esc(chart_id)}-t">{esc(title)}</title><desc id="{esc(chart_id)}-d">{esc(summary)}</desc>
      {grid}<line class="axis" x1="0" x2="{width}" y1="{height}" y2="{height}" {stroke}/>{wash}{line}{marks}{dot}{hits}</svg>
      <span class="x-label x-start">{esc(ago(seconds))}</span><span class="x-label x-end">Now</span></div>
      <ul class="legend">{legend}</ul>
      <details class="chart-data"><summary>Show data<span class="sr-only"> for {esc(title)}</span></summary><div class="scroll"><table><thead><tr><th scope="col">Time</th>
      <th scope="col">Average</th><th scope="col">Peak</th></tr></thead><tbody>{table}</tbody></table></div></details></figure>'''


def sparkline(rows, label, kind='percent'):
    """Small trend in the de-emphasis hue; the latest point carries the accent."""
    fmt = {'percent': percent, 'bytes': size}[kind]
    if len(rows) < 2:
        return '<span class="spark-empty">No trend yet</span>'
    width, height, pad = 120, 30, 4
    values = [avg for _, avg, _ in rows]
    low, high = (0, 100) if kind == 'percent' else (min(values) * 0.95, max(values) * 1.05 or 1)
    span = (high - low) or 1
    points = [(pad + index / (len(values) - 1) * (width - 2 * pad), height - pad - (value - low) / span * (height - 2 * pad))
              for index, value in enumerate(values)]
    path = ' '.join(f'{px:.1f},{py:.1f}' for px, py in points)
    last_x, last_y = points[-1]
    summary = f'{label}: {fmt(values[-1])} now, range {fmt(min(values))} to {fmt(max(values))} over 24 hours'
    return (f'<svg class="spark" viewBox="0 0 {width} {height}" role="img" aria-label="{esc(summary)}">'
            f'<title>{esc(summary)}</title><polyline points="{path}"/>'
            f'<circle cx="{last_x:.1f}" cy="{last_y:.1f}" r="3.5"/></svg>')


def level(fraction):
    return 'critical' if fraction >= 0.9 else 'warning' if fraction >= 0.75 else 'good'


def meter(label, used, total, text=None):
    """Fill carries severity; the track is a lighter step of the same ramp."""
    if not isinstance(used, (int, float)) or not isinstance(total, (int, float)) or total <= 0:
        return f'<div class="meter"><span class="meter-label">{esc(label)}</span><span class="meter-value">—</span></div>'
    fraction = max(0.0, min(1.0, used / total))
    state = level(fraction)
    words = {'good': 'Normal', 'warning': 'High', 'critical': 'Critical'}[state]
    return (f'<div class="meter meter-{state}"><span class="meter-label">{esc(label)}</span>'
            f'<span class="meter-value">{round(fraction * 100)}%<span class="sr-only"> {words}</span></span>'
            f'<svg viewBox="0 0 100 6" preserveAspectRatio="none" role="presentation" focusable="false">'
            f'<rect class="track" width="100" height="6" rx="3"/><rect class="fill" width="{max(fraction * 100, 3 if used else 0):.1f}" height="6" rx="3"/></svg>'
            f'<span class="meter-detail">{esc(text or "")}</span></div>')


def segmented(parts, total, label):
    """One whole split into parts, 8px, fully rounded ends, 2px surface gaps. ``parts`` = [(name, value, class)]."""
    if not total:
        return ''
    width, x, out = 600.0, 0.0, []
    shown = [(name, value, css) for name, value, css in parts if value > 0]
    for index, (name, value, css) in enumerate(shown):
        part = value / total * width
        gap = 2 if index < len(shown) - 1 else 0
        if part - gap > 0:
            out.append(f'<rect class="seg {esc(css)}" x="{x:.1f}" y="0" width="{max(part - gap, 1):.1f}" height="8" rx="4">'
                       f'<title>{esc(name)}: {esc(size(value))} ({value / total:.0%})</title></rect>')
        x += part
    legend = ''.join(f'<li><span class="key key-{esc(css)}"></span>{esc(name)} <strong>{esc(size(value))}</strong></li>'
                     for name, value, css in parts)
    return (f'<div class="segmented"><svg viewBox="0 0 600 8" preserveAspectRatio="none" role="img" aria-label="{esc(label)}">'
            f'<rect class="seg seg-rest" width="600" height="8" rx="4"/>{"".join(out)}</svg><ul class="legend">{legend}</ul></div>')


def uptime_strip(days, label):
    """Thirty days as bars: reporting all day, partly, not at all, or no data yet. Every bar carries its own words."""
    import datetime
    width, gap, height = 10, 3, 34
    bars, counts = [], {'up': 0, 'partial': 0, 'down': 0}
    for index, day in enumerate(days):
        fraction = day['fraction']
        state = 'none' if fraction is None else 'up' if fraction >= 0.995 else 'partial' if fraction >= 0.5 else 'down'
        if state in counts:
            counts[state] += 1
        words = {'none': 'no data', 'up': 'reporting all day', 'partial': 'reporting part of the day',
                 'down': 'mostly not reporting'}[state]
        name = datetime.datetime.fromtimestamp(day['at'], datetime.timezone.utc).strftime('%-d %b')
        share = '' if fraction is None else f' ({fraction * 100:.1f}%)'
        bars.append(f'<rect class="day day-{state}" x="{index * (width + gap)}" y="0" width="{width}" height="{height}" rx="2">'
                    f'<title>{esc(name)}: {esc(words)}{esc(share)}</title></rect>')
    total = len(days) * (width + gap) - gap
    parts = [f'{counts["up"]} full day{"s" if counts["up"] != 1 else ""}']
    if counts['partial']:
        parts.append(f'{counts["partial"]} partial')
    if counts['down']:
        parts.append(f'{counts["down"]} down')
    summary = f'{label}, last 30 days: ' + ', '.join(parts)
    return (f'<svg class="uptime" viewBox="0 0 {total} {height}" preserveAspectRatio="none" role="img" aria-label="{esc(summary)}">'
            f'<title>{esc(summary)}</title>{"".join(bars)}</svg>')
