"""在途接替：原承运方提出，出发机构确认地点和候选机构，候选组单独到岗。"""

from ..contract import clash, deny, identifier, missing, obj, patient_handle, text
from ..credentials import proof, registry
from ..evidence import ledger, receipts
from . import dispatch, orders

ACTIVE = ("proposed", "confirmed", "assigned", "ready")
CEREMONY_TTL = 180


def load(cx, code):
    row = cx.execute("SELECT * FROM relays WHERE code=?", (identifier(code, "接替编号"),)).fetchone()
    if row is None:
        missing()
    return row


def active(cx, trip_code):
    return cx.execute(
        """SELECT * FROM relays WHERE trip=? AND state IN ('proposed','confirmed','assigned','ready')
           ORDER BY created_at DESC LIMIT 1""",
        (trip_code,),
    ).fetchone()


def parties(trip, from_carrier, to_carrier):
    return trip["sender"], from_carrier, to_carrier, trip["destination"]


def relay_parties(trip, relay):
    return parties(trip, relay["from_carrier"], relay["to_carrier"])


def candidate_carrier(cx, sender, code):
    org = registry.employer(cx, identifier(code, "接替承运机构"), kinds={"carrier"})
    origin = registry.employer(cx, sender)
    if org["region"] != origin["region"]:
        clash("outside_region", "接替承运机构须与原服务区一致")
    return org["code"]


def propose(cx, now, identity, data):
    obj(data, required=("trip", "version", "relay", "to_carrier"))
    trip = orders.fetch(cx, data["trip"])
    orders.has_version(trip, data["version"])
    if identity.role != "dispatcher" or identity.employer != trip["carrier"]:
        deny("接替须由当前承担照护的承运方调度员提出")
    if trip["stage"] != "in_care" or trip["custody_org"] != trip["carrier"]:
        clash("not_in_care", "只有承运方正在照护的转运才能提出接替")
    target = candidate_carrier(cx, trip["sender"], data["to_carrier"])
    if target == trip["carrier"]:
        clash("same_carrier", "接替机构须是与原承运方不同的机构")
    if active(cx, trip["code"]) is not None:
        clash("relay_in_progress", "本转运已有进行中的接替")
    code = identifier(data["relay"], "接替编号")
    if cx.execute("SELECT 1 FROM relays WHERE code=?", (code,)).fetchone():
        clash("relay_exists", "接替编号已使用")
    cx.execute(
        """INSERT INTO relays(code,trip,from_carrier,to_carrier,proposed_by,from_plan,state,
                              created_at,changed_at)
           VALUES(?,?,?,?,?,?,'proposed',?,?)""",
        (code, trip["code"], trip["carrier"], target, identity.worker, trip["current_plan"], now, now),
    )
    ledger.append(cx, now, "relay_proposed", identity.worker, code, trip=trip["code"],
                  audience=parties(trip, trip["carrier"], target),
                  facts={"to_carrier": target, "version": trip["version"]})
    return {"trip": trip["code"], "relay": code, "state": "proposed", "from_carrier": trip["carrier"],
            "to_carrier": target, "version": trip["version"]}


def confirm(cx, now, identity, data):
    obj(data, required=("trip", "version", "relay", "location", "to_carrier"))
    trip = orders.fetch(cx, data["trip"])
    if not (identity.role in {"planner", "ward"} and identity.employer == trip["sender"]):
        deny("接替地点须由出发机构确认")
    orders.has_version(trip, data["version"])
    relay = load(cx, data["relay"])
    if relay["trip"] != trip["code"] or relay["state"] != "proposed":
        clash("relay_state", "接替尚未提出或已进入下一环节")
    target = candidate_carrier(cx, trip["sender"], data["to_carrier"])
    if target == relay["from_carrier"]:
        clash("same_carrier", "接替机构须与原承运方不同")
    location = text(data["location"], "接替地点", 120)
    cx.execute(
        """UPDATE relays SET state='confirmed',to_carrier=?,location=?,confirmed_at=?,changed_at=?
           WHERE code=? AND state='proposed'""",
        (target, location, now, now, relay["code"]),
    )
    ledger.append(cx, now, "relay_confirmed", identity.worker, relay["code"], trip=trip["code"],
                  audience=parties(trip, relay["from_carrier"], target),
                  facts={"location": location, "to_carrier": target})
    return {"trip": trip["code"], "relay": relay["code"], "state": "confirmed",
            "location": location, "to_carrier": target}


def assign(cx, now, identity, data):
    obj(data, required=("trip", "version", "relay", "plan", "driver", "escort", "vehicle"))
    trip = orders.fetch(cx, data["trip"])
    relay = load(cx, data["relay"])
    if relay["trip"] != trip["code"]:
        clash("relay_state", "接替编号与转运不符")
    if identity.role != "dispatcher" or identity.employer != relay["to_carrier"]:
        deny("候选派遣须由新承运机构调度员办理")
    if relay["state"] not in {"confirmed", "assigned"}:
        clash("relay_state", "接替尚未由出发机构确认地点")
    orders.has_version(trip, data["version"])
    if trip["stage"] != "in_care":
        clash("incorrect_stage", "转运已不在承运方照护的途中")
    code = identifier(data["plan"], "派遣编号")
    if cx.execute("SELECT 1 FROM plans WHERE code=?", (code,)).fetchone():
        clash("plan_exists", "派遣编号已存在")
    if relay["plan"] is not None and relay["plan"] != code:
        clash("relay_state", "接替候选已安排派遣")
    names = tuple(identifier(data[key], "派遣资源编号") for key in ("driver", "escort", "vehicle"))
    driver, drive_cert, escort, escort_cert, vehicle, vehicle_cert = dispatch.resources_for(
        cx, trip, now, *names, refresh=True, carrier=relay["to_carrier"], relay=True,
    )
    cx.execute(
        """INSERT INTO plans(code,trip,dispatcher,driver,driver_certificate,driver_epoch,
                             escort,escort_certificate,escort_epoch,vehicle,vehicle_certificate,vehicle_epoch,issued_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (code, trip["code"], identity.worker, driver["code"], drive_cert["code"], driver["epoch"],
         escort["code"], escort_cert["code"], escort["epoch"], vehicle["code"], vehicle_cert["code"],
         vehicle["epoch"], now),
    )
    # 原组照护责任与独占资源保持不变，只把候选组登记为当前派遣以便分别到岗确认。
    cx.execute(
        "UPDATE trips SET current_plan=?,changed_at=?,version=version+1 WHERE code=?",
        (code, now, trip["code"]),
    )
    cx.execute(
        "UPDATE relays SET plan=?,state='assigned',changed_at=? WHERE code=?",
        (code, now, relay["code"]),
    )
    ledger.append(cx, now, "relay_assigned", identity.worker, relay["code"], trip=trip["code"],
                  audience=relay_parties(trip, relay),
                  facts={"plan": code, "vehicle": vehicle["code"], "version": trip["version"] + 1})
    return {"trip": trip["code"], "relay": relay["code"], "plan": code, "state": "assigned",
            "version": trip["version"] + 1}


def cancel(cx, now, identity, data):
    obj(data, required=("trip", "version", "relay", "reason"))
    trip = orders.fetch(cx, data["trip"])
    relay = load(cx, data["relay"])
    if relay["trip"] != trip["code"]:
        clash("relay_state", "接替编号与转运不符")
    allowed = (
        identity.role in {"planner", "ward"} and identity.employer == trip["sender"]
        or identity.role == "dispatcher" and identity.employer in {relay["from_carrier"], relay["to_carrier"]}
    )
    if not allowed:
        deny("只有参与接替的调度员或出发机构可以取消候选")
    orders.has_version(trip, data["version"])
    if relay["state"] not in ACTIVE:
        clash("relay_state", "接替已经结束，不能取消候选")
    reason = text(data["reason"], "取消原因", 120)
    if relay["plan"] is not None:
        cx.execute(
            "UPDATE plans SET closed_at=?,close_reason='relay_canceled' WHERE code=? AND closed_at IS NULL",
            (now, relay["plan"]),
        )
    if trip["current_plan"] == relay["plan"]:
        cx.execute(
            """UPDATE trips SET current_plan=?,changed_at=?,version=version+1 WHERE code=?""",
            (relay["from_plan"], now, trip["code"]),
        )
    cx.execute(
        """UPDATE ceremonies SET state='void',changed_at=?,reason='relay_canceled'
           WHERE trip=? AND stage='relay' AND state='open'""",
        (now, trip["code"]),
    )
    cx.execute(
        "UPDATE relays SET state='canceled',canceled_at=?,changed_at=?,reason=? WHERE code=?",
        (now, now, reason, relay["code"]),
    )
    ledger.append(cx, now, "relay_canceled", identity.worker, relay["code"], trip=trip["code"],
                  audience=relay_parties(trip, relay), facts={"reason": reason})
    row = orders.fetch(cx, trip["code"])
    return orders.summary(row) | {"relay": relay["code"], "relay_state": "canceled", "reason": reason}


def open_handoff(cx, now, identity, data):
    obj(data, required=("trip", "version", "ceremony", "kind", "patient_alias", "location"))
    trip = orders.fetch(cx, data["trip"])
    orders.has_version(trip, data["version"])
    if trip["stage"] != "in_care":
        clash("incorrect_stage", "接替签认只适用于在途照护")
    relay = active(cx, trip["code"])
    if relay is None or relay["state"] != "ready":
        clash("relay_not_ready", "候选组尚未全部到岗确认")
    prior = dispatch.plan(cx, relay["from_plan"])
    if not (identity.role == "escort" and identity.worker == prior["escort"]
            and identity.employer == relay["from_carrier"]):
        deny("接替须由原随车照护员发起")
    if identity.certificate != prior["escort_certificate"]:
        clash("plan_qualification_changed", "原随车照护员资格已变化")
    current = dispatch.current_plan(cx, trip)
    if current["code"] != relay["plan"]:
        clash("plan_changed", "候选派遣已改变")
    if dispatch.qualifications(cx, now, current) is not None:
        clash("plan_qualification_changed", "候选组资格已变化")
    if not dispatch.credential_matches(cx, now, current, "escort"):
        clash("plan_qualification_changed", "新随车照护员资格已变化")
    if trip["patient_alias"] != patient_handle(data["patient_alias"]):
        clash("alias_mismatch", "患者代号与交接对象不符")
    location = text(data["location"], "接替地点", 120)
    code = identifier(data["ceremony"], "交接编号")
    if cx.execute("SELECT 1 FROM ceremonies WHERE code=?", (code,)).fetchone():
        clash("ceremony_exists", "此交接编号已使用")
    earlier = cx.execute(
        "SELECT * FROM ceremonies WHERE trip=? AND stage='relay' AND state='open'",
        (trip["code"],),
    ).fetchone()
    if earlier:
        if earlier["expires_at"] > now:
            clash("ceremony_in_progress", "本转运有进行中的接替签认")
        cx.execute(
            "UPDATE ceremonies SET state='void',changed_at=?,reason='expired' WHERE code=? AND state='open'",
            (now, earlier["code"]),
        )
    certificate = registry.held_certificate(cx, "worker", identity.certificate, identity.worker, now)
    badge = proof.credential_state(cx, now, identity.badge)
    expiry = min(now + CEREMONY_TTL, certificate["finish"], badge["valid_until"])
    cx.execute(
        """INSERT INTO ceremonies(code,trip,plan,stage,location,trip_version,starter,starter_org,starter_epoch,
                          starter_badge,starter_certificate,counterpart,started_at,expires_at,state,changed_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,'open',?)""",
        (code, trip["code"], current["code"], "relay", location, trip["version"], identity.worker,
         identity.employer, identity.credential_epoch, identity.badge, identity.certificate,
         current["escort"], now, expiry, now),
    )
    ledger.append(cx, now, "relay_handoff_opened", identity.worker, code, trip=trip["code"],
                  audience=relay_parties(trip, relay),
                  facts={"kind": "relay", "counterpart": current["escort"], "location": location,
                         "expires_at": expiry})
    return {"trip": trip["code"], "ceremony": code, "kind": "relay", "counterpart": current["escort"],
            "location": location, "expires_at": expiry}


def finish_handoff(cx, now, identity, ceremony, trip, data):
    orders.has_version(trip, ceremony["trip_version"])
    if ceremony["stage"] != "relay" or ceremony["state"] != "open":
        clash("ceremony_ended", "接替签认已完成或作废")
    if not ceremony["started_at"] <= now < ceremony["expires_at"]:
        clash("ceremony_expired", "接替签认已超过期限")
    if trip["stage"] != "in_care" or trip["custody_org"] != trip["carrier"]:
        clash("incorrect_stage", "转运已不再由原承运方照护")
    if trip["patient_alias"] != patient_handle(data["patient_alias"]):
        clash("alias_mismatch", "患者代号与交接对象不符")
    relay = active(cx, trip["code"])
    if relay is None or relay["state"] != "ready" or relay["plan"] != ceremony["plan"]:
        clash("relay_state", "接替候选已退出或不再有效")
    prior = dispatch.plan(cx, relay["from_plan"])
    current = dispatch.current_plan(cx, trip)
    if current["code"] != ceremony["plan"]:
        clash("plan_changed", "候选派遣已改变")
    if identity.role != "escort" or identity.worker != current["escort"]:
        deny("接替须由新随车照护员确认")
    if identity.certificate != current["escort_certificate"]:
        clash("plan_qualification_changed", "新随车照护员资格已变化")
    if dispatch.qualifications(cx, now, current) is not None:
        clash("plan_qualification_changed", "候选组资格已失效")
    if dispatch.occupied_now(cx, trip, current):
        clash("care_already_assumed", "候选组人员或车辆仍在承担其他照护")
    # 原车或原路线资格可以已经失效；责任交出只要求原随车照护员本人凭据仍有效。
    live = proof.stamp_live(cx, now, ceremony["starter_badge"], ceremony["starter"],
                            ceremony["starter_epoch"], ceremony["starter_certificate"])
    if not live:
        clash("starter_proof_changed", "原随车照护员凭据已经无效")
    row = receipts.record(cx, now, ceremony, trip, identity, relay["to_carrier"])
    cx.execute(
        """UPDATE trips SET carrier=?,custody_org=?,custody_worker=?,suspended=0,suspend_reason=NULL,
                  changed_at=?,version=version+1 WHERE code=? AND version=?""",
        (relay["to_carrier"], relay["to_carrier"], identity.worker, now, trip["code"], trip["version"]),
    )
    cx.execute(
        "UPDATE plans SET closed_at=?,close_reason='relay_completed' WHERE code=? AND closed_at IS NULL",
        (now, prior["code"]),
    )
    cx.execute("UPDATE ceremonies SET state='completed',changed_at=? WHERE code=?", (now, ceremony["code"]))
    # 同一转运上另一条合法路径的未完成签认随接替一并作废。
    cx.execute(
        """UPDATE ceremonies SET state='void',changed_at=?,reason='superseded'
           WHERE trip=? AND code<>? AND state='open'""",
        (now, trip["code"], ceremony["code"]),
    )
    cx.execute("UPDATE relays SET state='completed',changed_at=? WHERE code=?", (now, relay["code"]))
    ledger.append(cx, now, "custody_transferred", identity.worker, ceremony["code"], trip=trip["code"],
                  audience=relay_parties(trip, relay),
                  facts={"kind": "relay", "receipt": row["seq"], "to": relay["to_carrier"],
                         "from_carrier": relay["from_carrier"]})
    ledger.append(cx, now, "relay_completed", identity.worker, relay["code"], trip=trip["code"],
                  audience=relay_parties(trip, relay), facts={"plan": relay["plan"], "receipt": row["seq"]})
    return receipts.render(row, identity)
