"""Static demo content. Every company, building and person here is fictional."""

from __future__ import annotations

from dataclasses import dataclass, field

from app.core.tenancy import Role
from app.modules.orgs.models import Plan
from app.modules.tickets.domain import Category

DEMO_PASSWORD = "Demo@123"  # noqa: S105 - public demo accounts


def unsplash(photo: str) -> str:
    return f"https://images.unsplash.com/photo-{photo}?auto=format&fit=crop&w=1200&q=75"


@dataclass(frozen=True)
class TowerSpec:
    key: str
    name: str
    name_ar: str
    code: str
    community: str
    community_ar: str
    floors: int
    units_per_floor: int
    image: str
    lat: float
    lng: float


@dataclass(frozen=True)
class StaffSpec:
    email: str
    name: str
    role: Role
    towers: tuple[str, ...] = ()
    skills: tuple[Category, ...] = ()
    phone: str | None = None


@dataclass(frozen=True)
class OrgSpec:
    key: str
    name: str
    slug: str
    plan: Plan
    billing_email: str
    towers: tuple[TowerSpec, ...]
    staff: tuple[StaffSpec, ...]
    invoice_months: int
    notices: tuple[dict[str, object], ...] = field(default_factory=tuple)


SEABRIGHT = OrgSpec(
    key="seabright",
    name="Seabright Property Management",
    slug="seabright",
    plan=Plan.GROWTH,
    billing_email="accounts@seabright.binaya.demo",
    invoice_months=12,
    towers=(
        TowerSpec(
            "marina",
            "Marina Pearl Tower",
            "برج مارينا بيرل",
            "MPT",
            "Dubai Marina",
            "دبي مارينا",
            42,
            4,
            unsplash("1526495124232-a04e1849168c"),
            25.0805,
            55.1403,
        ),
        TowerSpec(
            "jlt",
            "Lakeview Heights",
            "ليك فيو هايتس",
            "LVH",
            "Jumeirah Lake Towers",
            "أبراج بحيرات جميرا",
            36,
            3,
            unsplash("1486406146926-c627a92ad1ab"),
            25.0693,
            55.1416,
        ),
        TowerSpec(
            "bb",
            "Canal Crest Residences",
            "كانال كرست ريزيدنسز",
            "CCR",
            "Business Bay",
            "الخليج التجاري",
            28,
            4,
            unsplash("1512453979798-5ea266f8880c"),
            25.1866,
            55.2639,
        ),
    ),
    staff=(
        StaffSpec("admin@binaya.demo", "Layla Haddad", Role.ORG_ADMIN, phone="+971 50 410 2231"),
        StaffSpec(
            "manager@binaya.demo", "Omar Siddiqui", Role.PROPERTY_MANAGER, ("marina", "jlt"), phone="+971 50 318 7702"
        ),
        StaffSpec("priya.raman@seabright.binaya.demo", "Priya Raman", Role.PROPERTY_MANAGER, ("bb",)),
        StaffSpec(
            "tech@binaya.demo",
            "Arjun Menon",
            Role.TECHNICIAN,
            ("marina", "jlt"),
            (Category.AC_HVAC, Category.ELECTRICAL),
            phone="+971 55 902 4417",
        ),
        StaffSpec(
            "bilal.khan@seabright.binaya.demo",
            "Bilal Khan",
            Role.TECHNICIAN,
            ("marina", "jlt"),
            (Category.PLUMBING, Category.CIVIL, Category.CLEANING),
        ),
        StaffSpec(
            "joseph.mathew@seabright.binaya.demo",
            "Joseph Mathew",
            Role.TECHNICIAN,
            ("marina", "jlt", "bb"),
            (Category.LIFT, Category.ELECTRICAL, Category.AC_HVAC),
        ),
        StaffSpec(
            "rashid.amiri@seabright.binaya.demo",
            "Rashid Al Amiri",
            Role.TECHNICIAN,
            ("marina", "jlt", "bb"),
            (Category.PEST_CONTROL, Category.CLEANING, Category.CIVIL, Category.OTHER),
        ),
        StaffSpec(
            "samir.fawzi@seabright.binaya.demo",
            "Samir Fawzi",
            Role.TECHNICIAN,
            ("bb",),
            (Category.AC_HVAC, Category.PLUMBING, Category.ELECTRICAL),
        ),
        StaffSpec("guard@binaya.demo", "Hamza Yousef", Role.SECURITY_GUARD, ("marina",), phone="+971 52 774 0193"),
        StaffSpec("kiran.thapa@seabright.binaya.demo", "Kiran Thapa", Role.SECURITY_GUARD, ("jlt",)),
        StaffSpec("daniel.okafor@seabright.binaya.demo", "Daniel Okafor", Role.SECURITY_GUARD, ("bb",)),
    ),
)

OASIS_LANE = OrgSpec(
    key="oasis",
    name="Oasis Lane Communities",
    slug="oasis-lane",
    plan=Plan.STARTER,
    billing_email="finance@oasislane.binaya.demo",
    invoice_months=6,
    towers=(
        TowerSpec(
            "downtown",
            "Boulevard Vista",
            "بوليفارد فيستا",
            "BVA",
            "Downtown Dubai",
            "وسط مدينة دبي",
            48,
            4,
            unsplash("1580674684081-7617fbf3d745"),
            25.1972,
            55.2744,
        ),
        TowerSpec(
            "jvc",
            "Circle Gardens",
            "سيركل جاردنز",
            "CGN",
            "Jumeirah Village Circle",
            "قرية جميرا الدائرية",
            14,
            8,
            unsplash("1574362848149-11496d93a7c7"),
            25.0590,
            55.2064,
        ),
    ),
    staff=(
        StaffSpec("nadia.farouk@oasislane.binaya.demo", "Nadia Farouk", Role.ORG_ADMIN),
        StaffSpec("vikram.shah@oasislane.binaya.demo", "Vikram Shah", Role.PROPERTY_MANAGER, ("downtown", "jvc")),
        StaffSpec(
            "ali.raza@oasislane.binaya.demo",
            "Ali Raza",
            Role.TECHNICIAN,
            ("downtown", "jvc"),
            (Category.AC_HVAC, Category.ELECTRICAL, Category.LIFT),
        ),
        StaffSpec(
            "mark.delacruz@oasislane.binaya.demo",
            "Mark Dela Cruz",
            Role.TECHNICIAN,
            ("downtown", "jvc"),
            (Category.PLUMBING, Category.CIVIL, Category.CLEANING, Category.PEST_CONTROL, Category.OTHER),
        ),
        StaffSpec("prakash.gurung@oasislane.binaya.demo", "Prakash Gurung", Role.SECURITY_GUARD, ("downtown",)),
        StaffSpec("yonas.bekele@oasislane.binaya.demo", "Yonas Bekele", Role.SECURITY_GUARD, ("jvc",)),
    ),
)

ORGS = (SEABRIGHT, OASIS_LANE)

SUPER_ADMIN = ("superadmin@binaya.demo", "Rana Aboud")

# Named demo residents: (email, name, org key, tower key, unit number, relation)
DEMO_RESIDENTS = (
    ("resident@binaya.demo", "Sara Khalid", "seabright", "marina", "1204", "owner"),
    ("resident2@binaya.demo", "Mariam Saeed", "oasis", "downtown", "2304", "tenant"),
)

FIRST_NAMES = (
    "Aisha",
    "Fatima",
    "Mohammed",
    "Ahmed",
    "Yusuf",
    "Hassan",
    "Noura",
    "Reem",
    "Khalid",
    "Rania",
    "Tariq",
    "Zainab",
    "Ravi",
    "Anjali",
    "Rohan",
    "Sneha",
    "Imran",
    "Ayesha",
    "Faisal",
    "Hina",
    "Maria",
    "Jose",
    "Angela",
    "Paolo",
    "Emily",
    "James",
    "Oliver",
    "Sophie",
    "Daniel",
    "Chloe",
    "Elena",
    "Dmitri",
    "Anna",
    "Ivan",
    "Mei",
    "Wei",
    "Hiroshi",
    "Yuki",
    "Lucas",
    "Camila",
    "Salma",
    "Karim",
    "Dina",
    "Youssef",
    "Leila",
    "Nikhil",
    "Pooja",
    "Arif",
    "Sana",
    "Grace",
)
LAST_NAMES = (
    "Nasser",
    "Rahman",
    "Iyer",
    "Pillai",
    "Qureshi",
    "Malik",
    "Santos",
    "Reyes",
    "Cruz",
    "Walker",
    "Bennett",
    "Ivanova",
    "Petrov",
    "Chen",
    "Wang",
    "Tanaka",
    "Silva",
    "Costa",
    "Saleh",
    "Aziz",
    "Hussain",
    "Sharma",
    "Kapoor",
    "Nair",
    "Fernandes",
    "Mendoza",
    "Novak",
    "Duarte",
    "Okoro",
    "Mensah",
    "Kamau",
    "Haider",
    "Shaikh",
    "Mahmoud",
    "Sultan",
    "Morgan",
    "Hughes",
    "Abbas",
    "Varma",
    "Lim",
)

# Base weekly tickets per 100 units, and a month-of-year multiplier (Jan..Dec). AC demand roughly
# triples in the Dubai summer; pests peak in spring and after the summer.
CATEGORY_RATES: dict[Category, tuple[float, tuple[float, ...]]] = {
    Category.AC_HVAC: (1.6, (0.5, 0.5, 0.7, 1.1, 1.8, 2.6, 3.0, 3.1, 2.4, 1.4, 0.8, 0.6)),
    Category.PLUMBING: (1.3, (1.2, 1.1, 1.0, 0.9, 0.9, 1.0, 1.0, 1.0, 0.9, 0.9, 1.0, 1.2)),
    Category.ELECTRICAL: (0.8, (0.8, 0.8, 0.9, 1.0, 1.2, 1.4, 1.5, 1.5, 1.3, 1.0, 0.9, 0.8)),
    Category.LIFT: (0.35, (1.0,) * 12),
    Category.PEST_CONTROL: (0.4, (0.8, 0.9, 1.4, 1.7, 1.5, 1.0, 0.8, 0.8, 1.3, 1.5, 1.1, 0.8)),
    Category.CLEANING: (0.5, (1.0,) * 12),
    Category.CIVIL: (0.35, (1.0,) * 12),
    Category.OTHER: (0.3, (1.0,) * 12),
}

# Where a ticket happens: probability it is a common area, and which areas.
COMMON_AREAS: dict[Category, tuple[float, tuple[str, ...]]] = {
    Category.LIFT: (1.0, ("Lift A", "Lift B", "Service lift")),
    Category.CLEANING: (0.7, ("Lobby", "Gym", "Pool deck", "Parking B1", "Garbage room")),
    Category.ELECTRICAL: (0.25, ("Parking B1", "Lobby", "Corridor lights")),
    Category.PEST_CONTROL: (0.2, ("Garbage room", "Pool deck")),
    Category.CIVIL: (0.35, ("Parking B1", "Lobby", "Main entrance")),
    Category.PLUMBING: (0.1, ("Gym showers", "Pool deck")),
    Category.AC_HVAC: (0.08, ("Lobby", "Gym")),
    Category.OTHER: (0.45, ("Main gate", "Lobby", "Parking B1")),
}

DESCRIPTIONS: dict[Category, tuple[str, ...]] = {
    Category.AC_HVAC: (
        "AC is not cooling at all, the apartment is very hot.",
        "Air conditioner in the master bedroom is leaking water onto the floor.",
        "AC is making a loud rattling noise at night.",
        "Thermostat is not responding and the AC is stuck on high.",
        "Bad smell coming from the AC vents in the living room.",
        "AC blowing warm air in the living room since yesterday.",
        "Water dripping from the AC duct in the hallway.",
        "المكيف لا يبرد والشقة حارة جداً",
        "تسريب ماء من المكيف في غرفة النوم الرئيسية",
    ),
    Category.PLUMBING: (
        "Kitchen sink is blocked and draining very slowly.",
        "Water leaking under the bathroom sink.",
        "No hot water since this morning.",
        "Toilet keeps running and won't stop flushing.",
        "Low water pressure in the shower.",
        "Water stain spreading on the bathroom ceiling, possible leak from upstairs.",
        "انسداد في مغسلة المطبخ والماء لا ينزل",
        "لا يوجد ماء ساخن في الحمام",
    ),
    Category.ELECTRICAL: (
        "Power socket in the kitchen is sparking.",
        "Lights in the bedroom keep flickering.",
        "Circuit breaker trips whenever the oven is on.",
        "Lights are off in this area since last night.",
        "No power in two rooms of the apartment.",
        "الأضواء ترمش باستمرار في غرفة المعيشة",
    ),
    Category.LIFT: (
        "The lift is stuck between floors and not moving.",
        "Lift doors are not closing properly.",
        "The lift is making a grinding noise while moving.",
        "Lift out of service since this morning.",
        "Lift buttons are not working on the ground floor.",
        "المصعد متوقف عن العمل منذ الصباح",
    ),
    Category.PEST_CONTROL: (
        "Cockroaches in the kitchen cabinets.",
        "Saw rats near the garbage room.",
        "Ants all over the kitchen counter.",
        "Bed bugs in the bedroom, need treatment.",
        "صراصير في خزائن المطبخ",
    ),
    Category.CLEANING: (
        "The floor is dirty and sticky, it has not been cleaned today.",
        "Garbage has not been collected from the chute room.",
        "There is a spill here that has not been cleaned.",
        "Pool water looks cloudy and there are leaves in it.",
    ),
    Category.CIVIL: (
        "Crack in the living room wall is getting bigger.",
        "Balcony door is jammed and won't slide.",
        "Tiles are coming loose in the bathroom.",
        "Paint is peeling off the ceiling after an old leak.",
        "Main door lock is broken and the door won't lock.",
    ),
    Category.OTHER: (
        "Intercom is not working, visitors cannot call the apartment.",
        "Parking access card stopped working.",
        "Need a replacement key for the mailbox.",
        "Noise from construction work late at night.",
    ),
}

RESOLUTION_NOTES: dict[Category, tuple[str, ...]] = {
    Category.AC_HVAC: (
        "Cleaned the filters and topped up refrigerant. Cooling normally now.",
        "Replaced the faulty capacitor on the outdoor unit.",
        "Cleared the blocked drain line, no more leaking.",
    ),
    Category.PLUMBING: (
        "Cleared the blockage in the trap and tested the drain.",
        "Replaced the flush valve.",
        "Replaced the water heater thermostat.",
    ),
    Category.ELECTRICAL: ("Replaced the damaged socket.", "Fixed a loose connection at the breaker."),
    Category.LIFT: ("Lift contractor reset the controller and adjusted the doors.",),
    Category.PEST_CONTROL: ("Gel treatment applied; follow-up visit in two weeks.",),
    Category.CLEANING: ("Area cleaned and housekeeping schedule updated.",),
    Category.CIVIL: ("Repaired and repainted.", "Re-aligned the door track and lubricated the rollers."),
    Category.OTHER: ("Issue resolved by the facilities team.",),
}

NOTICES: dict[str, tuple[dict[str, object], ...]] = {
    "seabright": (
        {
            "tower": None,
            "category": "safety",
            "pinned": True,
            "title_en": "Annual fire safety drill next Wednesday",
            "title_ar": "تمرين السلامة من الحرائق السنوي يوم الأربعاء القادم",
            "body_en": "Civil Defence will run the annual evacuation drill in all our towers on Wednesday at 10:00. "
            "Alarms will sound for about 15 minutes. Please follow the wardens to the assembly point.",
            "body_ar": "سيجري الدفاع المدني تمرين الإخلاء السنوي في جميع أبراجنا يوم الأربعاء الساعة 10:00. "
            "ستعمل أجهزة الإنذار لمدة 15 دقيقة تقريباً. يرجى اتباع المشرفين إلى نقطة التجمع.",
            "days_ago": 2,
        },
        {
            "tower": "marina",
            "category": "maintenance",
            "pinned": False,
            "title_en": "Lift B planned maintenance on Saturday, 9 AM to 1 PM",
            "title_ar": "صيانة مجدولة للمصعد B يوم السبت من 9 صباحاً حتى 1 ظهراً",
            "body_en": "Our lift contractor will service Lift B on Saturday morning. Lift A and the service lift "
            "remain available. Thank you for your patience.",
            "body_ar": "سيقوم مقاول المصاعد بصيانة المصعد B صباح السبت. "
            "يبقى المصعد A ومصعد الخدمة متاحين. شكراً لصبركم.",
            "days_ago": 1,
        },
        {
            "tower": "marina",
            "category": "event",
            "pinned": False,
            "title_en": "Pool deck reopens after renovation",
            "title_ar": "إعادة افتتاح سطح المسبح بعد التجديد",
            "body_en": "The pool deck is open again from 6 AM to 10 PM with new loungers and shade sails.",
            "body_ar": "سطح المسبح مفتوح مجدداً من 6 صباحاً حتى 10 مساءً مع كراسي ومظلات جديدة.",
            "days_ago": 6,
        },
        {
            "tower": "jlt",
            "category": "maintenance",
            "pinned": False,
            "title_en": "Water supply interruption on Tuesday, 10 AM to 12 PM",
            "title_ar": "انقطاع المياه يوم الثلاثاء من 10 صباحاً حتى 12 ظهراً",
            "body_en": "The main tank will be cleaned on Tuesday. Please store some water in advance.",
            "body_ar": "سيتم تنظيف الخزان الرئيسي يوم الثلاثاء. يرجى تخزين بعض المياه مسبقاً.",
            "days_ago": 3,
        },
        {
            "tower": "bb",
            "category": "event",
            "pinned": True,
            "title_en": "New Year's Eve: rooftop access by wristband only",
            "title_ar": "ليلة رأس السنة: الدخول إلى السطح بالأسورة فقط",
            "body_en": "Collect up to four wristbands per apartment from the concierge before 31 December to "
            "watch the fireworks from the rooftop.",
            "body_ar": "يمكن استلام حتى أربع أساور لكل شقة من الكونسيرج قبل 31 ديسمبر "
            "لمشاهدة الألعاب النارية من السطح.",
            "days_ago": 4,
        },
    ),
    "oasis": (
        {
            "tower": None,
            "category": "general",
            "pinned": False,
            "title_en": "Management office hours during the holidays",
            "title_ar": "ساعات عمل مكتب الإدارة خلال العطلات",
            "body_en": "The management office is open 9 AM to 5 PM, Monday to Saturday. Emergencies: call security.",
            "body_ar": "مكتب الإدارة مفتوح من 9 صباحاً حتى 5 مساءً من الاثنين إلى السبت. للطوارئ: اتصل بالأمن.",
            "days_ago": 5,
        },
        {
            "tower": "jvc",
            "category": "maintenance",
            "pinned": True,
            "title_en": "Quarterly pest control treatment this Thursday",
            "title_ar": "المعالجة الفصلية لمكافحة الحشرات يوم الخميس",
            "body_en": "Technicians will treat all common areas. Apartment treatment can be booked at reception.",
            "body_ar": "سيقوم الفنيون بمعالجة جميع المناطق المشتركة. يمكن حجز معالجة الشقق من الاستقبال.",
            "days_ago": 1,
        },
    ),
}

VISITOR_NAMES = (
    "Hannah Lee",
    "Rahul Verma",
    "Joy Santos",
    "Ahmed Fathi",
    "Lina Haddad",
    "Tom Becker",
    "Nour Khalil",
    "Vivek Rao",
    "Carla Mendes",
    "Sami Odeh",
    "Ella Brooks",
    "Usman Ghani",
    "Mira Patel",
    "Jonas Weber",
)
