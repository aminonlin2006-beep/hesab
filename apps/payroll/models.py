"""Payroll core models (phase 6). Money is integer Rials everywhere."""

from __future__ import annotations

from django.db import models
from django.db.models import Q

from apps.core.models import Business, User
from apps.ledger.models import JournalEntry

# 1405 defaults from docs/payroll-decision.md (verified parameters, editable per business).
DEFAULT_TAX_BRACKETS = [
    # [upper bound of monthly taxable income in Rials or None, rate percent]
    [400_000_000, 0],
    [800_000_000, 10],
    [1_000_000_000, 15],
    [1_200_000_000, 20],
    [1_400_000_000, 25],
    [None, 30],
]


class PayrollParameter(models.Model):
    """Yearly statutory parameters for one business; never hard-coded in calculation."""

    business = models.ForeignKey(Business, on_delete=models.PROTECT, related_name="payroll_parameters")
    year = models.PositiveIntegerField("سال")
    min_daily_wage_rial = models.BigIntegerField("حداقل مزد روزانه", default=5_541_850)
    housing_monthly_rial = models.BigIntegerField("حق مسکن پرداختی ماهانه", default=30_000_000)
    # Official-source assessment (docs/payroll-decision.md): whether the full
    # paid housing amount is insurable is NOT established (the first tamin
    # circular said 9,000,000 and no corrective text was seen), so the
    # insurable part is its own parameter. Default equals the paid amount,
    # which preserves the previous behaviour exactly.
    housing_insurable_monthly_rial = models.BigIntegerField(
        "حق مسکن مشمول بیمه ماهانه (نامشخص؛ پیش‌فرض برابر مسکن پرداختی)",
        default=30_000_000,
        help_text="شمول بیمهٔ حق مسکن با رقم کامل نامشخص است؛ مبنای بیمه از این "
        "پارامتر استفاده می‌کند، نه از کل مسکن پرداختی.",
    )
    # Bon stays 22,000,000: the reported rise to a 52,000,000 total is a
    # separate consumables allowance whose official notification is unclear,
    # so it is its own parameter defaulting to zero (not applied).
    bon_monthly_rial = models.BigIntegerField("بن ماهانه", default=22_000_000)
    consumable_allowance_monthly_rial = models.BigIntegerField(
        "کمک‌هزینهٔ اقلام مصرفی ماهانه (جدا از بن؛ ابلاغ نامشخص)",
        default=0,
        help_text="قلم جدا از بن است و بن را به ۵۲ میلیون نمی‌رساند؛ غیرمشمول "
        "بیمه است و خودکار از پایهٔ مالیات حذف نمی‌شود. پیش‌فرض صفر است تا "
        "ابلاغ رسمی روشن شود.",
    )
    married_monthly_rial = models.BigIntegerField("حق تأهل ماهانه", default=5_000_000)
    seniority_daily_rial = models.BigIntegerField("پایهٔ سنوات روزانه", default=166_667)
    seniority_monthly_rial = models.BigIntegerField("پایهٔ سنوات ماهانه", default=5_000_000)
    child_monthly_rial = models.BigIntegerField("حق اولاد هر فرزند", default=16_625_550)
    employee_insurance_percent = models.PositiveIntegerField("بیمهٔ کارگر ٪", default=7)
    employer_insurance_percent = models.PositiveIntegerField("بیمهٔ کارفرما ٪", default=20)
    unemployment_percent = models.PositiveIntegerField("بیمهٔ بیکاری ٪", default=3)
    insurance_cap_multiple = models.PositiveIntegerField("سقف مبنای بیمه (برابر حداقل)", default=7)
    tax_brackets = models.JSONField("پلکان مالیات حقوق", default=list)
    employer_insurance_exempt = models.BooleanField(
        "معافیت سهم کارفرما (فقط پس از استعلام شعبه)", default=False
    )
    # Phase 10 parameters. Sources: docs/payroll-decision.md (official
    # labour-law and Eid-law text; insurance inclusion per circular 4195).
    # Open items keep their uncertain labels below.
    overtime_percent = models.PositiveIntegerField("فوق‌العادهٔ اضافه‌کاری ٪ (مادهٔ ۵۹)", default=40)
    night_percent = models.PositiveIntegerField("فوق‌العادهٔ شب‌کاری غیرنوبتی ٪ (مادهٔ ۵۸)", default=35)
    holiday_percent = models.PositiveIntegerField("فوق‌العادهٔ تعطیل/جمعه‌کاری ٪ (مادهٔ ۶۲)", default=40)
    monthly_hours_divisor = models.PositiveIntegerField(
        "مبنای ساعات ماهانهٔ مزد ساعتی (نامطمئن؛ از مثال پژوهش ۲۲۰)", default=220,
        help_text="مزد ساعتی = مزد ماهانه ÷ این عدد. در منابع رسمی قطعی نشده و قابل‌ویرایش است.",
    )
    eid_days = models.PositiveIntegerField("عیدی: روزهای آخرین مزد (قانون ۱۳۷۰)", default=60)
    eid_cap_days = models.PositiveIntegerField("عیدی: سقف روزهای حداقل مزد", default=90)
    eid_tax_exempt_rial = models.BigIntegerField(
        "معافیت مالیاتی عیدی (۱/۱۲ معافیت مادهٔ ۸۴)", default=400_000_000
    )
    eid_excess_insurable = models.BooleanField(
        "مازاد عیدی بر سقف مشمول بیمه است (مورد اختلاف منابع؛ نامطمئن)", default=False,
        help_text="عیدی تا سقف قانونی غیرمشمول است؛ شمول مازاد در منابع ثانویه مورد اختلاف است.",
    )
    annual_paid_leave_days = models.PositiveIntegerField(
        "مرخصی استحقاقی سالانه (روز کاری، مادهٔ ۶۴)", default=26
    )
    sick_paid_percent = models.PositiveIntegerField(
        "درصد پرداخت کارفرما در مرخصی استعلاجی (نامطمئن؛ پیش‌فرض صفر)", default=0,
        help_text="در منابع موجود قاعدهٔ قطعی پرداخت کارفرما در استعلاجی نیست؛ "
        "پیش‌فرض صفر یعنی روز استعلاجی مزد ندارد تا پارامتر صریح شود.",
    )
    # Phase 12 parameters. Sources: docs/payroll-decision.md (official
    # labour-law arts. 55/56/24/31/66 and tax art. 91(5); insurance
    # inclusion per circular 4195). Open items keep uncertain labels.
    shift_morning_evening_percent = models.DecimalField(
        "نوبت‌کاری صبح و عصر ٪ مزد مبنا (مادهٔ ۵۶)", max_digits=5, decimal_places=2,
        default="10.00",
    )
    shift_morning_evening_night_percent = models.DecimalField(
        "نوبت‌کاری صبح و عصر و شب ٪ مزد مبنا (مادهٔ ۵۶)", max_digits=5,
        decimal_places=2, default="15.00",
    )
    shift_day_night_percent = models.DecimalField(
        "نوبت‌کاری صبح و شب یا عصر و شب ٪ مزد مبنا (مادهٔ ۵۶)", max_digits=5,
        decimal_places=2, default="22.50",
    )
    severance_days_per_year = models.PositiveIntegerField(
        "سنوات پایان کار: روزهای مزد به‌ازای هر سال سابقه (مادهٔ ۲۴/۳۱)", default=30,
        help_text="مادهٔ ۲۴ یک ماه آخرین حقوق برای هر سال و مادهٔ ۳۱ سی روز مزد "
        "برای بازنشستگی/ازکارافتادگی است؛ هر دو با این پارامتر بیان می‌شوند.",
    )
    severance_includes_fixed_allowances = models.BooleanField(
        "مبنای سنوات شامل مزایای ثابت است (نامشخص؛ پیش‌فرض فقط مزد مبنا)",
        default=False,
        help_text="مبنای دقیق «آخرین حقوق» در حضور مزایای ثابت در منابع تعیین "
        "نشده است؛ پیش‌فرض فقط مزد مبناست.",
    )
    severance_requires_one_year = models.BooleanField(
        "سنوات فقط با حداقل یک سال سابقه (نامشخص؛ پیش‌فرض تناسبی برای همه)",
        default=False,
        help_text="مادهٔ ۲۴ شرط یک سال دارد ولی تبصرهٔ ۴ مادهٔ ۷ برای قرارداد "
        "موقت تناسب با مدت کارکرد را می‌گوید؛ پیش‌فرض تناسبی است.",
    )
    severance_tax_exempt = models.BooleanField(
        "سنوات پایان کار معاف از مالیات است (مادهٔ ۹۱ بند ۵)", default=True
    )
    severance_insurable = models.BooleanField(
        "سنوات پایان کار مشمول بیمه است (بخشنامهٔ ۴۱۹۵: غیرمشمول)", default=False
    )
    leave_carryover_max_days = models.PositiveIntegerField(
        "سقف ذخیرهٔ مرخصی سالانه (روز، مادهٔ ۶۶)", default=9,
        help_text="ذخیرهٔ مرخصی بیش از این مقدار هشدار می‌دهد؛ خودکار حذف نمی‌شود.",
    )
    leave_buyout_tax_exempt = models.BooleanField(
        "بازخرید مرخصی معاف از مالیات است (مادهٔ ۹۱ بند ۵)", default=True
    )
    leave_buyout_insurable = models.BooleanField(
        "بازخرید مرخصی مشمول بیمه است (بخشنامهٔ ۴۱۹۵: غیرمشمول)", default=False
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["business", "year"], name="payroll_param_business_year_uniq"),
        ]
        ordering = ["-year"]

    def __str__(self) -> str:
        return f"پارامتر حقوق {self.year}"


class Employee(models.Model):
    WAGE_LABOUR = "labour"
    WAGE_AGREED = "agreed"
    WAGE_CHOICES = [(WAGE_LABOUR, "اداره‌کاری"), (WAGE_AGREED, "توافقی")]

    SEX_MALE = "مرد"
    SEX_FEMALE = "زن"
    SEX_CHOICES = [(SEX_MALE, "مرد"), (SEX_FEMALE, "زن")]

    business = models.ForeignKey(Business, on_delete=models.PROTECT, related_name="employees")
    first_name = models.CharField("نام", max_length=80)
    last_name = models.CharField("نام خانوادگی", max_length=80)
    father_name = models.CharField("نام پدر", max_length=80, blank=True)
    national_code = models.CharField("کد ملی", max_length=10, blank=True)
    insurance_number = models.CharField("شمارهٔ بیمه", max_length=8, blank=True)
    id_number = models.CharField("شمارهٔ شناسنامه", max_length=15, blank=True)
    id_place = models.CharField("محل صدور شناسنامه", max_length=60, blank=True)
    id_issue_date = models.DateField("تاریخ صدور شناسنامه", null=True, blank=True)
    birth_date = models.DateField("تاریخ تولد", null=True, blank=True)
    sex = models.CharField("جنسیت", max_length=3, choices=SEX_CHOICES, blank=True)
    nationality = models.CharField("ملیت", max_length=30, blank=True, default="ایرانی")
    job_title = models.CharField("شرح شغل", max_length=100, blank=True)
    job_code = models.CharField("کد شغل", max_length=6, blank=True)
    is_insured = models.BooleanField("بیمه‌شده", default=True)
    is_temporary = models.BooleanField("موقت", default=False)
    wage_type = models.CharField("نوع مزد", max_length=10, choices=WAGE_CHOICES, default=WAGE_LABOUR)
    agreed_monthly_rial = models.BigIntegerField("مزد توافقی ماهانه", default=0)
    extra_allowances_monthly_rial = models.BigIntegerField("مزایای ماهانهٔ اضافی", default=0)
    other_deductions_monthly_rial = models.BigIntegerField("سایر کسور ماهانه", default=0)
    is_married = models.BooleanField("متأهل", default=False)
    eligible_children = models.PositiveIntegerField("فرزندان واجد حق اولاد", default=0)
    seniority_eligible = models.BooleanField("واجد پایهٔ سنوات", default=False)
    # Opening unused paid-leave balance (milli-days); the live balance adds
    # accrual from posted monthly runs and subtracts leave taken/buyouts.
    opening_leave_balance_days_milli = models.BigIntegerField(
        "ماندهٔ آغازین مرخصی استحقاقی (هزارم روز)", default=0
    )
    tax_applies = models.BooleanField("مشمول مالیات حقوق", default=True)
    start_date = models.DateField("شروع به کار", null=True, blank=True)
    end_date = models.DateField("ترک کار", null=True, blank=True)
    is_active = models.BooleanField("فعال", default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["last_name", "first_name"]
        constraints = [
            models.CheckConstraint(condition=Q(agreed_monthly_rial__gte=0), name="employee_agreed_nonneg"),
            models.CheckConstraint(
                condition=Q(extra_allowances_monthly_rial__gte=0), name="employee_extra_nonneg"
            ),
            models.CheckConstraint(
                condition=Q(other_deductions_monthly_rial__gte=0), name="employee_deductions_nonneg"
            ),
        ]

    @property
    def full_name(self) -> str:
        return f"{self.first_name} {self.last_name}".strip()

    def __str__(self) -> str:
        return self.full_name


class WorkshopProfile(models.Model):
    """Employer/workshop identity for legal payroll exports (phase 7).

    The DSK_* rate/kind fields are configurable because their exact expected
    values are only secondary-sourced; see docs/payroll-legal-exports.md.
    """

    business = models.OneToOneField(
        Business, on_delete=models.PROTECT, related_name="workshop_profile"
    )
    workshop_code = models.CharField("کد کارگاه (۱۰ رقمی)", max_length=10, blank=True)
    workshop_name = models.CharField("نام کارگاه", max_length=100, blank=True)
    employer_name = models.CharField("نام کارفرما", max_length=100, blank=True)
    address = models.CharField("آدرس کارگاه", max_length=200, blank=True)
    list_number = models.CharField("شمارهٔ لیست", max_length=12, blank=True)
    list_description = models.CharField("شرح لیست", max_length=100, blank=True)
    # Unverified DSK header values (secondary sources only); editable per workshop.
    dsk_kind = models.PositiveIntegerField("نوع لیست DSK_KIND (تأییدنشده)", default=0)
    dsk_rate = models.PositiveIntegerField(
        "نرخ حق بیمه DSK_RATE (تأییدنشده؛ صفر یعنی جمع نرخ‌های پارامتر)", default=0
    )
    dsk_prate = models.PositiveIntegerField("نرخ پورسانتاژ DSK_PRATE (تأییدنشده)", default=0)
    dsk_bimh = models.BigIntegerField("DSK_BIMH (تأییدنشده)", default=0)
    mon_pym = models.CharField("ردیف پیمان MON_PYM (تأییدنشده)", max_length=3, default="000")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:
        return self.workshop_name or self.workshop_code or "پروفایل کارگاه"


class PayrollRun(models.Model):
    STATUS_DRAFT = "draft"
    STATUS_POSTED = "posted"
    STATUS_REVERSED = "reversed"
    STATUS_CHOICES = [
        (STATUS_DRAFT, "پیش‌نویس"),
        (STATUS_POSTED, "ثبت قطعی"),
        (STATUS_REVERSED, "برگشت‌خورده"),
    ]

    KIND_MONTHLY = "monthly"
    KIND_EID = "eid"
    KIND_SEVERANCE = "severance"
    KIND_LEAVE_BUYOUT = "leave_buyout"
    KIND_CHOICES = [
        (KIND_MONTHLY, "ماهانه"),
        (KIND_EID, "عیدی و پاداش پایان سال"),
        (KIND_SEVERANCE, "تسویهٔ سنوات پایان کار"),
        (KIND_LEAVE_BUYOUT, "بازخرید مرخصی استفاده‌نشده"),
    ]

    business = models.ForeignKey(Business, on_delete=models.PROTECT, related_name="payroll_runs")
    kind = models.CharField("نوع لیست", max_length=20, choices=KIND_CHOICES, default=KIND_MONTHLY)
    parameter = models.ForeignKey(PayrollParameter, on_delete=models.PROTECT, related_name="runs")
    year = models.PositiveIntegerField("سال")
    month = models.PositiveIntegerField("ماه")
    days_in_month = models.PositiveIntegerField("روزهای ماه", default=30)
    effective_date = models.DateField("تاریخ سند")
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_DRAFT)
    journal_entry = models.ForeignKey(
        JournalEntry, on_delete=models.PROTECT, null=True, blank=True, related_name="payroll_runs"
    )
    created_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="payroll_runs")
    created_at = models.DateTimeField(auto_now_add=True)
    posted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-year", "-month"]
        constraints = [
            models.UniqueConstraint(
                fields=["business", "year", "month", "kind"],
                condition=~Q(status="reversed"),
                name="payroll_run_business_period_uniq",
            ),
            models.CheckConstraint(condition=Q(month__gte=1, month__lte=12), name="payroll_run_month_range"),
            models.CheckConstraint(
                condition=Q(days_in_month__gte=29, days_in_month__lte=31), name="payroll_run_days_range"
            ),
        ]

    def __str__(self) -> str:
        return f"لیست حقوق {self.year}/{self.month}"


class Payslip(models.Model):
    """Snapshot of one employee in one run; amounts never recomputed after posting."""

    run = models.ForeignKey(PayrollRun, on_delete=models.CASCADE, related_name="payslips")
    employee = models.ForeignKey(Employee, on_delete=models.PROTECT, related_name="payslips")
    days_worked = models.PositiveIntegerField("روزهای کارکرد")
    base_wage_rial = models.BigIntegerField(default=0)
    seniority_rial = models.BigIntegerField(default=0)
    housing_rial = models.BigIntegerField(default=0)
    # Snapshot of the insurable part of housing actually used in the
    # insurance base (parameter may change after the run is built).
    housing_insurable_rial = models.BigIntegerField(default=0)
    bon_rial = models.BigIntegerField(default=0)
    consumable_allowance_rial = models.BigIntegerField(default=0)
    married_rial = models.BigIntegerField(default=0)
    child_rial = models.BigIntegerField(default=0)
    extra_allowances_rial = models.BigIntegerField(default=0)
    gross_rial = models.BigIntegerField(default=0)
    insurance_base_rial = models.BigIntegerField(default=0)
    employee_insurance_rial = models.BigIntegerField(default=0)
    employer_insurance_rial = models.BigIntegerField(default=0)
    unemployment_rial = models.BigIntegerField(default=0)
    tax_base_rial = models.BigIntegerField(default=0)
    tax_rial = models.BigIntegerField(default=0)
    other_deductions_rial = models.BigIntegerField(default=0)
    net_rial = models.BigIntegerField(default=0)
    # Phase 10 attendance + premiums snapshot (hours in milli-hours).
    overtime_hours_milli = models.BigIntegerField(default=0)
    night_hours_milli = models.BigIntegerField(default=0)
    holiday_days = models.PositiveIntegerField(default=0)
    paid_leave_days = models.PositiveIntegerField(default=0)
    sick_leave_days = models.PositiveIntegerField(default=0)
    unpaid_leave_days = models.PositiveIntegerField(default=0)
    overtime_rial = models.BigIntegerField(default=0)
    night_rial = models.BigIntegerField(default=0)
    holiday_rial = models.BigIntegerField(default=0)
    # Monthly Eid reserve accrued this month (not paid, not in gross/net).
    eid_accrual_rial = models.BigIntegerField(default=0)
    # Eid run only: Eid amount paid in this slip.
    eid_rial = models.BigIntegerField(default=0)
    # Phase 12 snapshot: shift work (arts. 55/56), severance reserve
    # accrual, leave accrual, and settlement-run amounts.
    SHIFT_NONE = "none"
    SHIFT_MORNING_EVENING = "morning_evening"
    SHIFT_MORNING_EVENING_NIGHT = "morning_evening_night"
    SHIFT_DAY_NIGHT = "day_night"
    SHIFT_CHOICES = [
        (SHIFT_NONE, "بدون نوبت‌کاری"),
        (SHIFT_MORNING_EVENING, "صبح و عصر"),
        (SHIFT_MORNING_EVENING_NIGHT, "صبح و عصر و شب"),
        (SHIFT_DAY_NIGHT, "صبح و شب یا عصر و شب"),
    ]
    shift_type = models.CharField(max_length=24, choices=SHIFT_CHOICES, default=SHIFT_NONE)
    shift_rial = models.BigIntegerField(default=0)
    severance_accrual_rial = models.BigIntegerField(default=0)
    leave_accrual_days_milli = models.BigIntegerField(default=0)
    severance_years_milli = models.BigIntegerField(default=0)
    severance_rial = models.BigIntegerField(default=0)
    leave_buyout_days_milli = models.BigIntegerField(default=0)
    leave_buyout_rial = models.BigIntegerField(default=0)

    class Meta:
        ordering = ["employee__last_name", "employee__first_name"]
        constraints = [
            models.UniqueConstraint(fields=["run", "employee"], name="payslip_run_employee_uniq"),
        ]

    @property
    def employer_cost_rial(self) -> int:
        return self.gross_rial + self.employer_insurance_rial + self.unemployment_rial


class PayrollPayment(models.Model):
    """Treasury payment closing a posted run obligation (2107/2108/2109)."""

    KIND_NET = "net"
    KIND_INSURANCE = "insurance"
    KIND_TAX = "tax"
    KIND_CHOICES = [
        (KIND_NET, "پرداخت خالص حقوق"),
        (KIND_INSURANCE, "واریز حق بیمه"),
        (KIND_TAX, "واریز مالیات حقوق"),
    ]
    STATUS_POSTED = "posted"
    STATUS_REVERSED = "reversed"

    run = models.ForeignKey(PayrollRun, on_delete=models.PROTECT, related_name="payments")
    kind = models.CharField(max_length=10, choices=KIND_CHOICES)
    financial_account = models.ForeignKey(
        "treasury.FinancialAccount", on_delete=models.PROTECT, related_name="payroll_payments"
    )
    amount_rial = models.BigIntegerField("مبلغ (ریال)")
    effective_date = models.DateField("تاریخ پرداخت")
    status = models.CharField(max_length=10, default=STATUS_POSTED)
    journal_entry = models.ForeignKey(
        JournalEntry, on_delete=models.PROTECT, null=True, blank=True,
        related_name="payroll_payments",
    )
    created_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="payroll_payments")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-effective_date", "-id"]
        constraints = [
            models.CheckConstraint(condition=Q(amount_rial__gt=0), name="payroll_payment_positive"),
        ]


class ProductionLaborLink(models.Model):
    """Recorded link between a production card's manual direct labour and a
    payroll payslip, so the same labour is not counted twice unnoticed."""

    production_order = models.ForeignKey(
        "production.ProductionOrder", on_delete=models.PROTECT,
        related_name="payroll_labor_links",
    )
    payslip = models.ForeignKey(Payslip, on_delete=models.PROTECT, related_name="production_labor_links")
    amount_rial = models.BigIntegerField("مبلغ دستمزد پیوندخورده (ریال)")
    note = models.CharField(max_length=200, blank=True, default="")
    created_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="production_labor_links")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-id"]
        constraints = [
            models.CheckConstraint(condition=Q(amount_rial__gt=0), name="prod_labor_link_positive"),
            models.UniqueConstraint(
                fields=["production_order", "payslip"], name="prod_labor_link_order_slip_uniq"
            ),
        ]
