"""«/raters» (/оценщики): how the participants rate #япокрасил works, for the chat's
administrators and the owner. Built from curator.voter_stats; this module only names
people and lays the numbers out -- as Telegram messages (each under the 4096-character
cap) and as a CSV with every number. Blocking (it reads the store): run it in a worker
thread.
"""

import csv
import io

import bot_users
import curator

MEDALS = {8: "🥇", 6: "🥈", 4: "🥉", 0: "🎨"}
TEXT_LIMIT = 3800   # a little under Telegram's 4096, for safety


def _names(entry):
    """{user id: "Имя (@ник)"}: the bot's own users first (a rater opens the Mini App from
    the bot's DM, so they are usually there), then portfolio authors and signed comments."""
    names = {int(person.user_id): person.label()
             for person in bot_users.registry().people() if str(person.user_id).isdigit()}
    for user_id, (name, username) in curator.known_names(entry).items():
        names.setdefault(user_id, bot_users.person_label(name, username, user_id))
    return names


def _split(level_counts):
    return " ".join(f"{MEDALS[level]}{level_counts[level]}" for level in (8, 6, 4, 0) if level_counts[level])


def _bias(value):
    return "—" if value is None else f"{value:+.1f}"


def _chunks(header, lines):
    """The lines as messages under TEXT_LIMIT, the header on the first."""
    messages, current = [], header
    for line in lines:
        if len(current) + len(line) + 1 > TEXT_LIMIT:
            messages.append(current)
            current = ""
        current += ("\n" if current else "") + line
    if current:
        messages.append(current)
    return messages


def build(entry):
    """(messages, csv text) -- or (one message, None) when nobody has rated yet."""
    raters = curator.voter_stats(entry)
    if not raters:
        return ["Работы #япокрасил пока никто не оценивал."], None
    names = _names(entry)
    name = lambda r: names.get(r["user_id"], f"id {r['user_id']}")
    votes = sum(r["votes"] for r in raters)
    overall = sum(r["average"] * r["votes"] for r in raters) / votes
    same = [r for r in raters if r["same"]]
    summary = [
        "📊 Оценщики работ #япокрасил",
        f"Оценивали: {len(raters)} чел., оценок всего: {votes}. Средняя оценка: {overall:.1f} "
        "(🎨 0 · 🥉 4 · 🥈 6 · 🥇 8).",
        "«К остальным» — насколько человек в среднем выше (+) или ниже (−) других оценщиков тех же работ.",
        "",
        f"⚠️ Ставят одно и то же — от {curator.OUTLIER_MIN_VOTES} оценок, "
        f"{round(curator.OUTLIER_SAME_SHARE * 100)}%+ одинаковых: {len(same) or 'никого'}",
    ]
    summary += [f"{i}. {name(r)} — {r['votes']} оц., {MEDALS[r['top']]} {round(r['top_share'] * 100)}%, "
                f"средняя {r['average']:.1f}, к остальным {_bias(r['bias'])}"
                for i, r in enumerate(sorted(same, key=lambda r: (-r['top_share'], -r['votes'])), start=1)]
    everyone = [f"{i}. {name(r)} — {r['votes']} · ср. {r['average']:.1f} · {_split(r['levels'])} · "
                f"к остальным {_bias(r['bias'])}{' ⚠️' if r['same'] else ''}"
                for i, r in enumerate(raters, start=1)]
    messages = ["\n".join(summary)] + _chunks("Все оценщики (больше оценок — выше):", everyone)
    table = io.StringIO()
    writer = csv.writer(table)
    writer.writerow(["user_id", "кто", "оценок", "средняя", "🥇 8", "🥈 6", "🥉 4", "🎨 0",
                     "частая", "доля частой", "к остальным", "одно и то же"])
    for r in raters:
        writer.writerow([r["user_id"], name(r), r["votes"], r["average"], r["levels"][8], r["levels"][6],
                         r["levels"][4], r["levels"][0], r["top"], r["top_share"],
                         "" if r["bias"] is None else r["bias"], "да" if r["same"] else ""])
    return messages, table.getvalue()
