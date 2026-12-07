from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from openai import OpenAI

from app.config import Config
from app.repositories.appointment import (
    cancel_owned_future_appointment,
    create_appointment,
    is_overlap_error,
    list_busy_for_availability,
    list_upcoming_for_customer,
    reschedule_owned_appointment,
)
from app.supabase_client import get_supabase

client = OpenAI(api_key=Config.OPENAI_API_KEY)


# ==============================================================================
# 1. STATO CONVERSAZIONE MINIMALE
# ==============================================================================
def new_state(existing_context: dict | None = None) -> dict:
    if not existing_context or not isinstance(existing_context, dict):
        return {"messages": list(), "last_interaction_at": None}
    return {
        "messages": existing_context.get("messages", list())[-20:],
        "last_interaction_at": existing_context.get("last_interaction_at"),
    }


# ==============================================================================
# 2. HELPER AGGIORNAMENTO NOMI SU CUSTOMERS (person_1, person_2)
# ==============================================================================
def _sync_customer_persons(customer: dict, new_person_name: str) -> None:
    clean_name = (new_person_name or "").strip()
    if not clean_name:
        return
    sb = get_supabase()
    cid = customer["id"]
    full_name = (customer.get("full_name") or "").strip()
    p1 = (customer.get("person_1") or "").strip()
    p2 = (customer.get("person_2") or "").strip()

    updates: dict[str, str] = dict()
    if not full_name:
        updates["full_name"] = clean_name
        full_name = clean_name

    existing_lower = {x.lower() for x in (full_name, p1, p2) if x}
    if clean_name.lower() not in existing_lower:
        if not p1:
            updates["person_1"] = clean_name
        elif not p2:
            updates["person_2"] = clean_name

    if updates:
        sb.table("customers").update(updates).eq("id", cid).execute()


# ==============================================================================
# 3. CALENDARIO A 30 GIORNI + ORARI SETTIMANALI NEL PROMPT + WELCOME HEADER
# ==============================================================================
def _parse_tenant_info(tenant: dict) -> dict:
    info = tenant.get("info") or {}
    if isinstance(info, str):
        try:
            info = json.loads(info)
        except Exception:
            info = {}
    return info if isinstance(info, dict) else {}


def _build_tenant_welcome_header(tenant: dict, knowledge: dict) -> str:
    """Costruisce l'intestazione con i dati del tenant da mostrare a inizio sessione."""
    business_name = (tenant.get("business_name") or "").strip()
    specialty = (tenant.get("specialty") or "").strip()
    info = _parse_tenant_info(tenant)

    phone = (info.get("phone") or info.get("whatsapp_number") or "").strip()
    email = (info.get("email") or "").strip()
    website = (info.get("website") or "").strip()

    lines = []
    if business_name:
        header = f"🏢 *{business_name}*"
        if specialty:
            header += f" – _{specialty}_"
        lines.append(header)

    # Sedi da knowledge (tabella locations)
    locations = knowledge.get("locations") or []
    if locations:
        for loc in locations:
            loc_name = (loc.get("name") or "").strip()
            city = (loc.get("city") or "").strip()
            address = (loc.get("address") or "").strip()
            addr_parts = [p for p in [address, city] if p]
            if addr_parts:
                prefix = f"📍 *{loc_name}:* " if (loc_name and len(locations) > 1) else "📍 "
                lines.append(f"{prefix}{', '.join(addr_parts)}")

    # Contatti da tenant.info
    contacts = []
    if phone:
        contacts.append(f"📞 {phone}")
    if email:
        contacts.append(f"✉️ {email}")
    if website:
        contacts.append(f"🌐 {website}")
    if contacts:
        lines.append(" | ".join(contacts))

    # Orari: mostra SOLO i giorni in cui è realmente aperto e uniforma i trattini
    wh_text = (knowledge.get("working_hours_text") or "").strip()
    if wh_text and "Nessun orario" not in wh_text:
        open_days = []
        for line in wh_text.splitlines():
            if not line.lower().endswith("chiuso"):
                clean_line = line.replace("–", "-").replace(" · ", " / ")
                open_days.append(clean_line)
        if open_days:
            lines.append("\n🕒 *Orari di apertura:*\n" + "\n".join(open_days))

    if not lines:
        return ""

    return "\n".join(lines) + "\n\n───────────────\n\n"


def _build_30_days_calendar(tz_name: str) -> str:
    tz = ZoneInfo(tz_name or "Europe/Rome")
    now = datetime.now(tz)
    giorni = ["Lunedì", "Martedì", "Mercoledì", "Giovedì", "Venerdì", "Sabato", "Domenica"]
    lines = list()
    lines.append(f"OGGI È: {giorni[now.weekday()]} {now.strftime('%Y-%m-%d')} alle ore {now.strftime('%H:%M')}")
    lines.append("CALENDARIO PROSSIMI 30 GIORNI (usa esclusivamente queste date YYYY-MM-DD):")
    for i in range(30):
        d = now + timedelta(days=i)
        lines.append(f"- {giorni[d.weekday()]}: {d.strftime('%Y-%m-%d')}")
    return "\n".join(lines)


def _build_working_hours_summary(tenant_id: str) -> str:
    sb = get_supabase()
    giorni = {
        1: "Lunedì",
        2: "Martedì",
        3: "Mercoledì",
        4: "Giovedì",
        5: "Venerdì",
        6: "Sabato",
        7: "Domenica",
    }
    wh = (
        sb.table("working_hours")
        .select("day_of_week, start_time, end_time")
        .eq("tenant_id", tenant_id)
        .eq("active", True)
        .order("day_of_week")
        .order("start_time")
        .execute()
        .data or list()
    )
    if not wh:
        return "Nessun orario di apertura configurato."
    by_day: dict[int, list[str]] = dict()
    for row in wh:
        dow = int(row["day_of_week"])
        st = str(row["start_time"])[:5]
        en = str(row["end_time"])[:5]
        by_day.setdefault(dow, list()).append(f"{st}-{en}")
    lines = list()
    for dow in range(1, 8):
        if dow in by_day:
            lines.append(f"- {giorni[dow]}: {', '.join(by_day[dow])}")
        else:
            lines.append(f"- {giorni[dow]}: CHIUSO")
    return "\n".join(lines)


def _compute_free_slots_single_day(
    tenant_id: str,
    target_date: str,
    duration_min: int,
    tz_name: str,
    min_lead_hours: int = 2,
) -> list[str]:
    sb = get_supabase()
    d_obj = date.fromisoformat(target_date)
    dow = d_obj.isoweekday()

    hol = (
        sb.table("holidays")
        .select("id")
        .eq("date", target_date)
        .limit(1)
        .execute()
        .data or list()
    )
    if hol:
        return list()

    exc = (
        sb.table("calendar_exceptions")
        .select("type, start_time, end_time")
        .eq("tenant_id", tenant_id)
        .eq("date", target_date)
        .eq("active", True)
        .execute()
        .data or list()
    )
    if any(e["type"] == "closed" for e in exc):
        return list()

    wh = (
        sb.table("working_hours")
        .select("start_time, end_time")
        .eq("tenant_id", tenant_id)
        .eq("day_of_week", dow)
        .eq("active", True)
        .execute()
        .data or list()
    )
    if not wh:
        return list()

    busy_rows = list_busy_for_availability(tenant_id, target_date, target_date)
    busy_intervals: list[tuple[datetime, datetime]] = list()
    for b in busy_rows:
        st = datetime.combine(d_obj, time.fromisoformat(str(b["appointment_time"])[:8]))
        en = st + timedelta(minutes=b.get("duration_minutes") or 30)
        busy_intervals.append((st, en))

    for e in exc:
        if e["type"] == "closed_period" and e.get("start_time") and e.get("end_time"):
            st = datetime.combine(d_obj, time.fromisoformat(str(e["start_time"])[:8]))
            en = datetime.combine(d_obj, time.fromisoformat(str(e["end_time"])[:8]))
            busy_intervals.append((st, en))

    tz = ZoneInfo(tz_name or "Europe/Rome")
    earliest_allowed = (datetime.now(tz) + timedelta(hours=min_lead_hours)).replace(tzinfo=None)
    free_slots: set[str] = set()

    for w in wh:
        curr = datetime.combine(d_obj, time.fromisoformat(str(w["start_time"])[:8]))
        end_w = datetime.combine(d_obj, time.fromisoformat(str(w["end_time"])[:8]))
        while curr + timedelta(minutes=duration_min) <= end_w:
            slot_end = curr + timedelta(minutes=duration_min)
            if curr >= earliest_allowed:
                overlap = any(curr < b_end and slot_end > b_start for b_start, b_end in busy_intervals)
                if not overlap:
                    free_slots.add(curr.strftime("%H:%M"))
            curr += timedelta(minutes=30)

    return sorted(free_slots)


def _compute_free_slots_range(
    tenant_id: str,
    date_from: str,
    date_to: str,
    duration_min: int,
    tz_name: str,
    min_lead_hours: int = 2,
) -> dict[str, list[str]]:
    start_d = date.fromisoformat(date_from)
    end_d = min(date.fromisoformat(date_to), start_d + timedelta(days=6))
    result: dict[str, list[str]] = dict()
    curr_d = start_d
    while curr_d <= end_d:
        iso_d = curr_d.isoformat()
        slots = _compute_free_slots_single_day(tenant_id, iso_d, duration_min, tz_name, min_lead_hours)
        if slots:
            result[iso_d] = slots
        curr_d += timedelta(days=1)
    return result


# ==============================================================================
# 4. TOOL SQL DISPONIBILI PER L'AI
# ==============================================================================
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_my_appointments",
            "description": "Recupera gli appuntamenti futuri confermati di questo cliente e verifica quanti ne ha attivi.",
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_free_slots",
            "description": "Restituisce gli orari liberi reali per un giorno singolo (date_from == date_to) o per un intervallo fino a 7 giorni.",
            "parameters": {
                "type": "object",
                "properties": {
                    "date_from": {
                        "type": "string",
                        "description": "Data inizio YYYY-MM-DD",
                    },
                    "date_to": {
                        "type": "string",
                        "description": "Data fine YYYY-MM-DD",
                    },
                    "service_name": {
                        "type": "string",
                        "description": "Nome esatto del servizio scelto",
                    },
                },
                "required": ["date_from", "date_to"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "book_appointment",
            "description": "Salva una nuova prenotazione SOLO dopo conferma esplicita del cliente (massimo 2 appuntamenti futuri per cliente).",
            "parameters": {
                "type": "object",
                "properties": {
                    "date": {
                        "type": "string",
                        "description": "YYYY-MM-DD",
                    },
                    "time": {
                        "type": "string",
                        "description": "HH:MM",
                    },
                    "service_name": {
                        "type": "string",
                        "description": "Nome esatto del servizio",
                    },
                    "person_name": {
                        "type": "string",
                        "description": "Nome e cognome della persona per cui si prenota",
                    },
                },
                "required": [
                    "date",
                    "time",
                    "service_name",
                    "person_name",
                ],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "reschedule_appointment",
            "description": "Sposta un appuntamento esistente a nuova data/ora SOLO dopo conferma esplicita del cliente.",
            "parameters": {
                "type": "object",
                "properties": {
                    "appointment_id": {
                        "type": "string",
                        "description": "UUID dell'appuntamento da spostare",
                    },
                    "new_date": {
                        "type": "string",
                        "description": "Nuova data YYYY-MM-DD",
                    },
                    "new_time": {
                        "type": "string",
                        "description": "Nuovo orario HH:MM",
                    },
                },
                "required": [
                    "appointment_id",
                    "new_date",
                    "new_time",
                ],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cancel_appointment",
            "description": "Cancella un appuntamento esistente SOLO dopo conferma esplicita del cliente.",
            "parameters": {
                "type": "object",
                "properties": {
                    "appointment_id": {
                        "type": "string",
                        "description": "UUID dell'appuntamento da cancellare",
                    },
                },
                "required": ["appointment_id"],
            },
        },
    },
]
# ============================================================
# 5. ENTRY POINT CHIAMATO DA prepare_whatsapp_message
# ============================================================

def respond(
    state: dict,
    message_text: str,
    button_reply_id: str | None,
    tenant: dict,
    customer: dict,
    knowledge: dict,
) -> tuple[dict, str, list | None]:

    tenant_id = tenant["id"]
    customer_id = customer["id"]
    tz_name = tenant.get("timezone") or "Europe/Rome"
    min_lead_hours = int(tenant.get("min_lead_hours") or 2)

    user_input = (button_reply_id or message_text or "").strip()

    # Legge il tempo di reset del messaggio di benvenuto
    # Default: 720 minuti = 12 ore

    tenant_info = _parse_tenant_info(tenant)

    try:
        reset_minutes = int(
            tenant_info.get("welcome_reset_minutes", 720)
        )
    except (ValueError, TypeError):
        reset_minutes = 720

    sb = get_supabase()

    services = (
        sb.table("services")
        .select("id, name, duration_minutes, price")
        .eq("tenant_id", tenant_id)
        .eq("active", True)
        .order("sort_order")
        .execute()
        .data or list()
    )

    services_by_name = {
        s["name"].strip().lower(): s
        for s in services
    }

    default_duration = (
        services[0]["duration_minutes"]
        if services else 30
    )

    services_text = "\n".join(
        [
            f"- {s['name']} ({s['duration_minutes']} min, {s.get('price') or 0}€)"
            for s in services
        ]
    ) or "- Consulenza standard (30 min)"

    customer_name = (
        customer.get("full_name") or ""
    ).strip()

    customer_info = (
        f"Nome titolare numero WhatsApp: {customer_name}"
        if customer_name
        else "Nome titolare numero WhatsApp: SCONOSCIUTO (chiedi nome e cognome prima di confermare)."
    )
    history = list(state.get("messages", list()))

    tz = ZoneInfo(tz_name)
    now_dt = datetime.now(tz)

    # Verifica se è il primo messaggio o se è trascorso
    # il tempo di reset configurato

    is_first_reply = len(history) == 0
    last_ts = state.get("last_interaction_at")

    if not is_first_reply and last_ts and reset_minutes > 0:
        try:
            last_dt = datetime.fromisoformat(last_ts)

            if (now_dt - last_dt) >= timedelta(minutes=reset_minutes):
                is_first_reply = True

        except Exception:
            pass

    history.append({
        "role": "user",
        "content": user_input,
    })

    messages = [
        {"role": "system", "content": system_prompt}
    ] + history

    welcome_prefix = (
        _build_tenant_welcome_header(tenant, knowledge)
        if is_first_reply else ""
    )

    # ========================================================
    # CICLO PRINCIPALE OPENAI
    # ========================================================

    for _ in range(5):

        response = client.chat.completions.create(
            model="gpt-4o",
            messages=messages,
            tools=TOOLS,
            temperature=0.1,
        )

        msg = response.choices[0].message

        if not msg.tool_calls:

            raw_reply = msg.content or "Come posso aiutarti?"

            final_reply = (
                f"{welcome_prefix}{raw_reply}"
                if welcome_prefix else raw_reply
            )

            history.append({
                "role": "assistant",
                "content": final_reply,
            })

            new_ctx = {
                "messages": history[-20:],
                "last_interaction_at": now_dt.isoformat(),
            }

            return new_ctx, final_reply, None

        messages.append(
            msg.model_dump(exclude_none=True)
        )

        # ====================================================
        # ESECUZIONE TOOLS
        # ====================================================

        for tc in msg.tool_calls:

            fn_name = tc.function.name

            args = json.loads(
                tc.function.arguments or "{}"
            )

            try:

                # --------------------------------------------
                # RECUPERA APPUNTAMENTI
                # --------------------------------------------

                if fn_name == "get_my_appointments":

                    appts = list_upcoming_for_customer(
                        tenant_id,
                        customer_id,
                        limit=5,
                        tz_name=tz_name,
                    )

                    for a in appts:
                        if a.get("person_name"):
                            _sync_customer_persons(
                                customer,
                                a["person_name"],
                            )

                    tool_result = {
                        "appointments": appts,
                        "active_future_count": len(appts),
                        "max_allowed": 2,
                    }

                # --------------------------------------------
                # VERIFICA DISPONIBILITÀ
                # --------------------------------------------

                elif fn_name == "check_free_slots":

                    srv = services_by_name.get(
                        (args.get("service_name") or "").strip().lower()
                    )

                    dur = (
                        srv["duration_minutes"]
                        if srv else default_duration
                    )

                    slots_map = _compute_free_slots_range(
                        tenant_id,
                        args["date_from"],
                        args["date_to"],
                        dur,
                        tz_name,
                        min_lead_hours,
                    )

                    tool_result = {
                        "available_slots_by_date": slots_map
                    }

                # --------------------------------------------
                # NUOVA PRENOTAZIONE
                # --------------------------------------------

                elif fn_name == "book_appointment":

                    existing = list_upcoming_for_customer(
                        tenant_id,
                        customer_id,
                        limit=5,
                        tz_name=tz_name,
                    )

                    if len(existing) >= 2:

                        tool_result = {
                            "error": (
                                "LIMITE_RAGGIUNTO: Il cliente ha già "
                                "2 appuntamenti futuri fissati. "
                                "Non è possibile fissarne un terzo."
                            )
                        }

                    else:

                        srv_key = (
                            args.get("service_name") or ""
                        ).strip().lower()

                        srv = (
                            services_by_name.get(srv_key)
                            or (services[0] if services else None)
                        )

                        p_name = (
                            args.get("person_name")
                            or customer_name
                            or ""
                        ).strip()

                        if p_name:
                            _sync_customer_persons(
                                customer,
                                p_name,
                            )

                        res = create_appointment(
                            tenant_id=tenant_id,
                            appointment_date=args["date"],
                            appointment_time=args["time"],
                            duration_minutes=(
                                srv["duration_minutes"]
                                if srv else default_duration
                            ),
                            source="manual",
                            customer_id=customer_id,
                            phone_number=customer.get("phone_number"),
                            service=(
                                srv["name"]
                                if srv else args.get("service_name")
                            ),
                            service_id=(
                                srv["id"]
                                if srv else None
                            ),
                            person_name=p_name or None,
                            notes="Prenotato via WhatsApp AI",
                        )

                        tool_result = {
                            "status": "confirmed",
                            "appointment": res,
                        }

                # --------------------------------------------
                # SPOSTAMENTO APPUNTAMENTO
                # --------------------------------------------

                elif fn_name == "reschedule_appointment":

                    res = reschedule_owned_appointment(
                        tenant_id=tenant_id,
                        customer_id=customer_id,
                        appointment_id=args["appointment_id"],
                        appointment_date=args["new_date"],
                        appointment_time=args["new_time"],
                        timezone=tz_name,
                    )

                    tool_result = {
                        "status": (
                            "rescheduled" if res else "not_found"
                        ),
                        "appointment": res,
                    }

                # --------------------------------------------
                # CANCELLAZIONE APPUNTAMENTO
                # --------------------------------------------

                elif fn_name == "cancel_appointment":

                    res = cancel_owned_future_appointment(
                        tenant_id=tenant_id,
                        customer_id=customer_id,
                        appointment_id=args["appointment_id"],
                        tz_name=tz_name,
                    )

                    tool_result = {
                        "status": (
                            "cancelled" if res else "not_found"
                        )
                    }

                else:

                    tool_result = {
                        "error": "Funzione non valida"
                    }

            except Exception as exc:

                if is_overlap_error(exc):

                    tool_result = {
                        "error": (
                            "Slot appena occupato da un altro cliente, "
                            "scegli un altro orario."
                        )
                    }

                else:

                    tool_result = {
                        "error": str(exc)
                    }

            # -----------------------------------------------
            # RISULTATO TOOL
            # -----------------------------------------------

            messages.append({
                "role": "tool",
                "tool_call_id": tc.id,
                "content": json.dumps(
                    tool_result,
                    ensure_ascii=False,
                    default=str,
                ),
            })

    # ========================================================
    # RISPOSTA DI FALLBACK
    # ========================================================

    fallback = (
        "Scusa, ho avuto un piccolo problema tecnico. Puoi ripetere?"
    )

    final_fallback = (
        f"{welcome_prefix}{fallback}"
        if welcome_prefix else fallback
    )

    history.append({
        "role": "assistant",
        "content": final_fallback,
    })

    new_ctx = {
        "messages": history[-20:],
        "last_interaction_at": now_dt.isoformat(),
    }

    return new_ctx, final_fallback, None
