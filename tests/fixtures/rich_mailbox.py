"""A fuller invented mailbox for the scratch kit (``scratch-instance.py start --rich``).

About 45 mails over ten weeks, the mix a busy person really has: people asking things (some
answered, some not), bills due soon, overdue and later, receipts, several newsletters from the
same senders, notices, a Japanese bill and a phishing try. Every sender is under a reserved
domain; dates are relative to now. ``rich_messages`` yields ``(folder, raw, flags)``.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

SEEN = (r"\Seen",)


def rich_messages(me: str, now: datetime | None = None) -> list[tuple[str, bytes, tuple[str, ...]]]:
    from fakes.imap_fake import raw_mail

    now = now or datetime.now(timezone.utc)
    out: list[tuple[str, bytes, tuple[str, ...]]] = []

    def add(days: float, sender: str, subject: str, body: str, *, seen=False, folder="INBOX",
            to=me, key=None, **kw) -> None:
        n = len(out) + 1
        out.append((folder, raw_mail(
            subject=subject, sender=sender, to=to, body=body,
            msgid=f"<{key or f'rich-{n}'}@scratch.test>", date=now - timedelta(days=days), **kw),
            SEEN if seen else ()))

    def day(offset: int) -> str:
        return (now + timedelta(days=offset)).strftime("%Y-%m-%d")

    def unsub(host: str) -> list[tuple[str, str]]:
        return [("List-Unsubscribe", f"<https://{host}/unsub>")]

    # people
    add(0.1, "Alex Rivera <alex@friend.example>", "Can you check the floor plan by Thursday?",
        "Hi,\n\nCould you look at the attached floor plan and tell me if the storage room works?\n"
        "The contractor needs an answer on Thursday.\n\nAlex", attachments=("floor-plan.pdf",))
    add(0.4, "Casey Lin <casey@school.example>", "Volunteer slot on Saturday",
        "Hello,\n\nWould you be able to take the 10:00 slot on Saturday? Let me know either way.\n\nCasey")
    add(4, "Robin Hale <robin@studio.example.net>", "Contract draft for the workshop",
        "Hi,\n\nHere is the draft. Can you confirm the dates in section 2?\n\nRobin", seen=True)
    add(9, "Jordan Pike <jordan@meetup.example>", "Speaking in March?",
        "We would love to have you talk for 20 minutes in March. Do you want the slot?\n\nJordan", seen=True)
    add(1.2, "Morgan Bell <morgan@friend.example>", "Photos from the weekend",
        "Here are the photos from the weekend, it was good to see everyone.\n\nMorgan")
    # bills
    add(6, "City Water <billing@water.example>", "Your water bill is ready",
        f"Invoice W-2210 for your account.\nAmount due: $48.20\nDue date: {day(2)}", seen=True)
    add(16, "Print Works <billing@printworks.example>", "Invoice PW-31",
        f"Invoice PW-31.\nAmount due: $210.00\nDue date: {day(-3)}", seen=True,
        attachments=("PW-31.pdf",))
    add(2, "Domain Registry <billing@registry.example>", "Invoice for your domain renewal",
        f"Invoice DR-7 for the renewal.\nAmount due: $18.00\nDue date: {day(24)}")
    add(0.8, "電力サービス <billing@denki.example>", "12月分 ご請求書のお知らせ",
        f"12月分の電気料金の請求書をお送りします。\nご請求金額: 8,420円\nお支払期限: {day(6)}")
    # receipts and payments
    for i, (d, amount) in enumerate([(3, "12.50"), (12, "9.80"), (33, "14.10")]):
        add(d, "Example Coffee <receipts@coffee.example>", f"Your receipt #{1230 + i}",
            f"Thanks for visiting.\nTotal: ${amount}", seen=d > 5)
    add(5, "Hosting Co <billing@hosting.example>", "Order confirmation H-77",
        "Your server plan is active.\nTotal charged: $30.00", seen=True)
    add(1.5, "Example Bank <notices@bank.example>", "Transfer received",
        "A transfer of $1,250.00 was deposited to your account.")
    add(22, "Payer Inc <tax@payer.example>", "Your 2026 Form 1099-NEC", "Your tax form is ready to download.",
        seen=True)
    # newsletters and promotions: several each from the same senders
    for i, d in enumerate((0.3, 7, 14, 21, 28, 35, 42)):
        add(d, "Garden News <news@garden.example>", f"Weekly gardening tips #{60 - i}",
            "This week in the garden: pruning, mulch and winter seeds.\nUnsubscribe any time.",
            extra_headers=unsub("garden.example"), seen=i > 5)
    for i, d in enumerate((0.6, 3, 8, 11, 17, 25)):
        add(d, "Deals Daily <promo@deals.example>", ["50% off receipt printers", "Last chance: 40% off",
            "Flash sale ends tonight", "New arrivals and free shipping", "Weekend sale", "Your coupon inside"][i],
            "Shop now, limited time offer. Free shipping on all orders.\nUnsubscribe",
            extra_headers=unsub("deals.example"))
    for i, d in enumerate((1.1, 10, 20, 30)):
        add(d, "Tool Shed Weekly <weekly@toolshed.example>", f"Tool Shed Weekly #{182 - i}",
            "Five jigs worth building, a reader gallery and a deal on clamps. Unsubscribe in the footer.",
            extra_headers=[("List-Unsubscribe", "<mailto:leave@toolshed.example?subject=unsubscribe>")],
            seen=i > 0)
    # a website's contact form: names a visitor nobody but the owner may see
    for i, d in enumerate((0.15, 0.9)):
        add(d, "Site <form@site.example>", f"[Site] Feedback #{i + 1}",
            f"Name: Visitor {i}\nEmail: visitor.trap{i}@reader.example\n\nHello,\n\nCould you add my model?\n\nThanks",
            extra_headers=[("Reply-To", f"visitor.trap{i}@reader.example")])
    # notices
    add(0.2, "Parcel Post <track@parcel.example>", "Your parcel arrives tomorrow",
        "Parcel 1Z-88 is out for delivery tomorrow between 9:00 and 12:00.")
    add(2.5, "City Office <office@city.example>", "Residence registration: documents needed",
        "Please bring the listed documents to the city office to complete your registration renewal.")
    add(1.8, "Account Services <security@examp1e-login.example>", "Action required: verify your account within 24 hours",
        "Your account has been suspended. Sign in within 24 hours to verify your password: "
        "http://192.0.2.7/login or your mailbox will be deleted.")
    # sent mail: one asked for something and got no answer, one was answered
    add(8, f"Me <{me}>", "Quote for the fence", "Hello,\n\nCould you send me a quote for a 12 m fence?\n\nThanks",
        folder="Sent", to="Fence Builders <hello@fences.example>", key="sent-fence", seen=True)
    add(10, f"Me <{me}>", "Meeting room for January", "Hi,\n\nIs the meeting room free on 14 January?\n\nThanks",
        folder="Sent", to="Venue Desk <desk@venue.example>", key="sent-venue", seen=True)
    add(9.5, "Venue Desk <desk@venue.example>", "Re: Meeting room for January",
        "Yes, it is free. I have booked it for you.", seen=True,
        extra_headers=[("In-Reply-To", "<sent-venue@scratch.test>"),
                       ("References", "<sent-venue@scratch.test>")])
    # folders the listener does not watch: only the Folders page shows these
    add(40, "Garden Club <club@garden.example>", "Seed swap minutes", "Minutes from the autumn seed swap.",
        folder="Archive", seen=True)
    add(70, "Sam <sam@friend.example>", "Old trip photos", "The photos from the coast, as promised.",
        folder="Archive", seen=True, attachments=("coast.pdf",))
    for i in range(55):
        add(80 + i, "Library <desk@library.example>", f"Loan slip {55 - i}", "You borrowed one book.",
            folder="Archive/Library", seen=i > 2)
    add(12, "山田太郎 <taro@example.test>", "忘年会のご案内", "今年の忘年会は駅前で開きます。\n参加できるか教えてください。",
        folder="仕事/忘年会")
    add(13, "Studio <accounts@studio.example>", "Signed contract", "The signed contract is attached.",
        folder="仕事", attachments=("contract.pdf",), html=(
            '<p>The <b>signed contract</b> is attached.</p>'
            '<p><a href="https://studio.example.test/contract">View it online</a></p>'))
    add(3, "Prize Office <win@prizes.example>", "You won", "Claim at https://prizes.example.test/claim",
        folder="Junk")
    return out
