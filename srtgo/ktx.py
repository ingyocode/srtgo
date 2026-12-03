"""코레일 예매 어댑터.

srtgo가 쓰는 Korail 인터페이스를 korail_py_sdk 위에 맞춘다.
앱 무결성 토큰(DynaPath), NetFunnel 대기열, 로그인 비밀번호 암호화는
korail_py_sdk가 담당한다. 좌석/예약/승차권 표시와 예약대기(STANDBY) 처리는
이 어댑터에서 srtgo가 기대하는 형태로 변환한다.
"""

import re
from datetime import datetime, timedelta, timezone
from enum import Enum

from korail_py_sdk import (
    CardPayment,
    KorailApiError,
    KorailAuthError,
    KorailNoResultsError,
    KorailPassengerCounts,
    KorailReservationJobType,
    KorailReserveOption,
    KorailSeatClass,
    KorailSoldOutError,
    KorailTransportError,
    OriginalTicketReference,
    PaidTicket,
)
from korail_py_sdk import Korail as _Facade

# 한국시간. 실행 환경 타임존과 무관하게 항상 UTC+9로 계산한다.
KST = timezone(timedelta(hours=9))

# srtgo.py가 쓰는 예외 이름을 korail_py_sdk 타입에 연결한다.
# KorailError는 SDK 최상위 예외로 두어, srtgo의 `except KorailError`가 API 오류와
# 전송 오류를 모두 잡도록 한다.
KorailError = KorailApiError  # 최상위 (API/전송/인증/대기열 공통)
# KorailAuthError: 세션 만료 또는 로그인 거부
# KorailSoldOutError: 잔여석 없음
# KorailTransportError: 연결/전송 오류

# srtgo가 쓰는 좌석 선택 옵션 (일반실/특실 우선/전용)
ReserveOption = KorailReserveOption


class TrainType(str, Enum):
    """srtgo가 쓰는 열차 종류 필터. 값은 코레일 trnGpCd."""

    ALL = "109"
    KTX = "100"


class _Passenger:
    """승객수를 담는 경량 객체. srtgo는 count 속성과 타입으로 구분한다."""

    def __init__(self, count=1):
        self.count = int(count)


class AdultPassenger(_Passenger):
    pass


class ChildPassenger(_Passenger):
    pass


class SeniorPassenger(_Passenger):
    pass


class Disability1To3Passenger(_Passenger):
    pass


class Disability4To6Passenger(_Passenger):
    pass


# 승객 타입을 KorailPassengerCounts 필드로 매핑한다.
_COUNT_FIELDS = {
    AdultPassenger: "adult",
    ChildPassenger: "child",
    SeniorPassenger: "senior",
    Disability1To3Passenger: "severe_disability",
    Disability4To6Passenger: "mild_disability",
}

__all__ = [
    "AdultPassenger",
    "ChildPassenger",
    "Disability1To3Passenger",
    "Disability4To6Passenger",
    "Korail",
    "KorailAuthError",
    "KorailError",
    "KorailSoldOutError",
    "KorailTransportError",
    "ReserveOption",
    "SeniorPassenger",
    "TrainType",
]


def _to_counts(passengers):
    """srtgo 승객 객체 목록을 KorailPassengerCounts로 합산한다."""
    if not passengers:
        return None
    totals = {}
    for passenger in passengers:
        field = _COUNT_FIELDS.get(type(passenger), "adult")
        totals[field] = totals.get(field, 0) + int(getattr(passenger, "count", 1))
    return KorailPassengerCounts(**totals)


def _normalize_login_id(value):
    """로그인 ID 정규화. 이메일은 그대로, 그 외(회원번호/전화)는 숫자만 남긴다."""
    text = (value or "").strip()
    if "@" in text:
        return text
    digits = re.sub(r"\D", "", text)
    return digits or text


def _fmt_date(value):
    if not value or len(value) < 8:
        return value or ""
    return f"{int(value[4:6])}월 {int(value[6:8])}일"


def _fmt_time(value):
    if not value or len(value) < 4:
        return value or ""
    return f"{value[0:2]}:{value[2:4]}"


def _base_line(name, date, dep, arr, dep_time, arr_time):
    return f"[{name}] {date}, {dep or '?'}~{arr or '?'}({dep_time}~{arr_time})"


def _augment(line, *, price=None, pnr=None, waiting=False, paid=False):
    if price:
        try:
            line += f" {int(price):,}원"
        except (TypeError, ValueError):
            pass
    status = []
    if waiting:
        status.append("예약대기")
    elif paid:
        status.append("발권완료")
    if status:
        line += " [" + "/".join(status) + "]"
    if pnr:
        line += f" ({pnr})"
    return line


class _Train:
    """조회된 열차. srtgo가 쓰는 좌석 판정과 표시 문자열을 TrainSummary에 얹는다."""

    def __init__(self, train):
        self._t = train

    def has_seat(self):
        return self._t.has_seat()

    def has_general_seat(self):
        return self._t.has_general_seat()

    def has_special_seat(self):
        return self._t.has_special_seat()

    def has_waiting_list(self):
        return self._t.has_waiting_list()

    def __repr__(self):
        t = self._t
        name = t.train_class_name or t.train_group_name or "열차"
        line = _base_line(
            name,
            _fmt_date(t.departure_date),
            t.departure_station_name,
            t.arrival_station_name,
            _fmt_time(t.departure_time),
            _fmt_time(t.arrival_time),
        )
        special = "특실 " + ("예약가능" if t.has_special_seat() else "매진")
        general = "일반실 " + ("예약가능" if t.has_general_seat() else "매진")
        line += f" {special} {general}"
        if t.has_waiting_list():
            line += " 예약대기 신청하기"
        return line

    __str__ = __repr__


class _Seat:
    """예약 상세의 좌석 한 자리. srtgo가 reserve.tickets로 출력한다."""

    def __init__(self, seat):
        self._s = seat

    def __repr__(self):
        s = self._s
        parts = []
        if s.car_no:
            parts.append(f"{s.car_no}호차")
        if s.seat_no:
            parts.append(str(s.seat_no))
        label = " ".join(parts) or "좌석"
        if s.room_class_name:
            label += f" ({s.room_class_name})"
        if s.received_amount:
            try:
                label += f" {int(s.received_amount):,}원"
            except (TypeError, ValueError):
                pass
        return label

    __str__ = __repr__


class _Reservation:
    """결제 전 예약. srtgo가 쓰는 tickets/is_waiting/is_ticket/paid를 얹는다.

    결제/취소에 쓸 원본 예약(ReservationHoldResponse)은 hold로 지연 조회한다.
    """

    def __init__(
        self,
        korail,
        *,
        hold=None,
        pnr_no=None,
        train=None,
        waiting=False,
        paid=False,
        display=None,
    ):
        self._korail = korail
        self._hold = hold
        self._train = train
        self.pnr_no = pnr_no or (hold.pnr_no if hold is not None else None)
        self._waiting = waiting
        self.paid = paid
        self.is_ticket = False
        self._display = display
        self._tickets = None

    @property
    def is_waiting(self):
        return self._waiting

    @property
    def hold(self):
        if self._hold is None:
            if not self.pnr_no:
                raise KorailError("예약 번호가 없습니다")
            self._hold = self._korail.reservations.find(self.pnr_no)
        return self._hold

    @property
    def tickets(self):
        if self._tickets is None:
            self._tickets = self._load_seats()
        return self._tickets

    def _load_seats(self):
        try:
            detail = self._korail.reservations.detail(self.hold)
        except KorailError:
            return []
        seats = []
        for journey in detail.journeys:
            for seat in journey.seats:
                seats.append(_Seat(seat))
        return seats

    def __repr__(self):
        if self._display is not None:
            return self._display
        t = self._train
        if t is not None:
            line = _base_line(
                t.train_class_name or t.train_group_name or "열차",
                _fmt_date(t.departure_date),
                t.departure_station_name,
                t.arrival_station_name,
                _fmt_time(t.departure_time),
                _fmt_time(t.arrival_time),
            )
        else:
            line = "예약"
        price = None
        if self._hold is not None:
            price = self._hold.total_price or self._hold.received_amount
        return _augment(line, price=price, pnr=self.pnr_no, waiting=self._waiting)

    __str__ = __repr__


class _Ticket:
    """발권 완료된 승차권. srtgo가 쓰는 is_ticket을 얹고 환불 참조를 만든다."""

    def __init__(self, ticket):
        self._t = ticket
        self.is_ticket = True
        self.pnr_no = ticket.pnr_no

    @property
    def train_no(self):
        return self._t.trains[0].train_no if self._t.trains else ""

    def original_reference(self):
        t = self._t
        return OriginalTicketReference(
            t.sale_window_no, t.sale_date, t.sale_sequence, t.return_password
        )

    def paid_ticket(self):
        t = self._t
        return PaidTicket(
            t.pnr_no,
            t.sale_date,
            t.sale_window_no,
            t.sale_sequence,
            t.return_password,
            self.train_no,
        )

    def __repr__(self):
        t = self._t
        tr = t.trains[0] if t.trains else None
        if tr is None:
            return f"승차권 ({t.pnr_no})"
        line = _base_line(
            tr.train_class_name or "열차",
            _fmt_date(tr.departure_date or tr.run_date),
            tr.departure_station_name,
            tr.arrival_station_name,
            _fmt_time(tr.departure_time),
            _fmt_time(tr.arrival_time),
        )
        seat = []
        if tr.car_no:
            seat.append(f"{tr.car_no}호차")
        if tr.seat_no:
            seat.append(str(tr.seat_no))
        if seat:
            line += " " + " ".join(seat)
        if tr.received_amount:
            try:
                line += f" {int(tr.received_amount):,}원"
            except (TypeError, ValueError):
                pass
        return line + f" ({t.pnr_no})"

    __str__ = __repr__


class Korail:
    """srtgo가 쓰는 코레일 인터페이스 (korail_py_sdk 어댑터)."""

    def __init__(self, korail_id, korail_pw, auto_login=True, verbose=False):
        # validate_stations=False: 역 이름 검증을 서버에 맡겨 기존 동작과 맞춘다.
        self._korail = _Facade(validate_stations=False)
        self.korail_id = korail_id
        self.korail_pw = korail_pw
        self.verbose = verbose
        if auto_login:
            self.login(korail_id, korail_pw)

    @property
    def is_login(self):
        """SRT 클래스와 이름을 맞춘 별칭."""
        return self._korail.client.session.current is not None

    def login(self, korail_id=None, korail_pw=None):
        if korail_id:
            self.korail_id = korail_id
        if korail_pw:
            self.korail_pw = korail_pw

        try:
            session = self._korail.login(
                _normalize_login_id(self.korail_id), self.korail_pw
            )
        except KorailAuthError as err:
            # 아이디/비밀번호 오류는 예외 대신 False로 알린다 (srtgo.py가 is_login으로 확인).
            print(f"로그인 실패: {err}")
            return False

        print(f"로그인 성공 (회원번호: {session.member_no})")
        return True

    def logout(self):
        self._korail.logout()

    def search_train(
        self,
        dep,
        arr,
        date=None,
        time=None,
        train_type=TrainType.ALL,
        passengers=None,
        include_no_seats=False,
        include_waiting_list=False,
    ):
        group_code = str(train_type.value if isinstance(train_type, TrainType) else train_type)
        try:
            result = self._korail.trains.search(
                dep,
                arr,
                depart_after=self._depart_after(date, time),
                passengers=_to_counts(passengers),
                train_group_code=group_code,
                include_no_seats=include_no_seats,
                include_waiting_list=include_waiting_list,
            )
        except KorailNoResultsError:
            return []
        return [_Train(train) for train in result.trains]

    @staticmethod
    def _depart_after(date, time):
        """date(YYYYMMDD)/time(HHMMSS)를 KST datetime으로. 지난 시각은 지금으로 올린다.

        오래 도는 예매 대기 루프에서 고정된 출발 시각이 현재를 지나면 지난 날짜로
        조회가 거부되므로, 지난 시각은 현재로 올려 루프가 멈추지 않게 한다.
        """
        if not date and not time:
            return None
        now = datetime.now(KST)
        moment = datetime.strptime(
            (date or now.strftime("%Y%m%d")) + (time or now.strftime("%H%M%S")),
            "%Y%m%d%H%M%S",
        ).replace(tzinfo=KST)
        return max(moment, now)

    def reserve(self, train, passengers=None, option=ReserveOption.GENERAL_FIRST):
        summary = train._t if isinstance(train, _Train) else train
        counts = _to_counts(passengers)
        if summary.has_seat():
            hold = self._korail.reservations.create(
                summary, passengers=counts, option=option
            )
            waiting = False
        elif summary.has_waiting_list():
            # 예약대기는 일반실만 신청한다.
            hold = self._korail.client.reserve(
                summary,
                passengers=counts,
                seat_class=KorailSeatClass.GENERAL,
                job_type=KorailReservationJobType.STANDBY,
            )
            waiting = True
        else:
            hold = self._korail.reservations.create(
                summary, passengers=counts, option=option
            )
            waiting = False
        return _Reservation(self._korail, hold=hold, train=summary, waiting=waiting)

    def reservations(self):
        try:
            response = self._korail.reservations.all()
        except KorailNoResultsError:
            return []
        out = []
        for item in response.trains:
            seat_count = item.seat_count or 0
            paid = item.payment_flag == "Y"
            waiting = (not paid) and seat_count == 0
            display = _augment(
                _base_line(
                    item.train_class_name or "열차",
                    _fmt_date(item.run_date),
                    item.departure_station,
                    item.arrival_station,
                    _fmt_time(item.departure_time),
                    _fmt_time(item.arrival_time),
                ),
                price=item.reserved_amount,
                pnr=item.pnr_no,
                waiting=waiting,
                paid=paid,
            )
            out.append(
                _Reservation(
                    self._korail,
                    pnr_no=item.pnr_no,
                    waiting=waiting,
                    paid=paid,
                    display=display,
                )
            )
        return out

    def tickets(self):
        try:
            response = self._korail.tickets.all()
        except KorailNoResultsError:
            return []
        out = []
        for reservation in response.reservations:
            if reservation.is_history or reservation.is_finished:
                continue
            for ticket in reservation.tickets:
                out.append(_Ticket(ticket))
        return out

    def pay_with_card(
        self,
        rsv,
        card_number,
        card_password,
        birthday,
        card_expire,
        installment=0,
        card_type="J",
    ):
        if not isinstance(rsv, _Reservation):
            raise TypeError("rsv must be a reservation instance")

        card = CardPayment(
            card_number=card_number,
            card_password=card_password,
            card_expire=card_expire,
            birthday=birthday,
            installment=str(int(installment)),
            card_type=card_type if card_type in ("J", "S") else "J",
        )
        self._korail.reservations.pay(rsv.hold, card)
        rsv.paid = True
        return True

    def cancel(self, rsv):
        if not isinstance(rsv, _Reservation):
            raise TypeError("rsv must be a reservation instance")
        self._korail.reservations.cancel(rsv.hold)
        return True

    def refund(self, ticket):
        if not isinstance(ticket, _Ticket):
            raise TypeError("ticket must be a ticket instance")
        commission = self._korail.tickets.refund_fee(ticket.original_reference())
        self._korail.tickets.refund(ticket.paid_ticket(), commission=commission)
        return True
