import io
import re
from datetime import datetime, timedelta

from dateutil.relativedelta import relativedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.mail import send_mail
from django.db import transaction
from django.db.models import Count, Prefetch, Sum
from django.db.models.functions import TruncMonth
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify
from django.views.generic import CreateView, DetailView, ListView, TemplateView, UpdateView, View
from django_q.tasks import async_task
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import Image as RLImage, Paragraph, SimpleDocTemplate, Spacer

from apps.home.forms import (
    AlumniDigitalIDApplicationForm, AlumniProfileForm, AlumniRegistrationForm, ContactForm,
    MembershipUpdateForm, PhoneLoginRequestForm, ProfileClaimCodeForm, ProfileClaimSearchForm,
)
from apps.home.models import*
from apps.home.payments import initiate_payment
from apps.home import services
from apps.student.forms import ScholarshipApplicationForm
from apps.student.models import ScholarshipApplication
from apps.user.mixins import StaffOrSuperuserRequiredMixin

# Create your views here.

MOBILE_USER_AGENT_RE = re.compile(r"Mobi|Android|iPhone|iPad|iPod", re.IGNORECASE)


def _is_mobile_request(request):
    """Same shape as apps/staff/views.py's own helper -- not shared/
    imported cross-app since it's a two-line regex check, not worth a
    new module just to avoid the duplication."""
    return bool(MOBILE_USER_AGENT_RE.search(request.META.get("HTTP_USER_AGENT", "")))


class LinkedImage(RLImage):
    """Same as apps/staff/views.py's own LinkedImage -- a reportlab Image
    flowable with a clickable link annotation overlaid on the drawn image
    area, so tapping the QR code in a PDF viewer opens `url` directly."""

    def __init__(self, filename, width, height, url):
        super().__init__(filename, width=width, height=height)
        self.url = url

    def draw(self):
        super().draw()
        self.canv.linkURL(
            self.url,
            (0, 0, self.drawWidth, self.drawHeight),
            relative=1,
            thickness=0,
        )







# Maps each ProgramArea.name to its dedicated Banner image field (see
# Banner model's own comment, apps/home/models.py) -- a renamed/added/
# removed program needs a matching entry here and a matching field there.
PROGRAM_AREA_IMAGE_FIELDS = {
    "Affinity programs": "affinity_programs_image",
    "Career and professional programs": "career_professional_programs_image",
    "Off-campus programs": "off_campus_programs_image",
    "On-campus programs": "on_campus_programs_image",
    "Engagement of alumni of online and part-time degree programs": "online_part_time_alumni_image",
    "Programs for undergraduate students and undergraduate young alumni": "undergraduate_alumni_programs_image",
}


def uon_alumni_home(request):
    program_areas = list(ProgramArea.objects.filter(is_active=True).order_by("order"))
    banner = Banner.objects.first()
    for program in program_areas:
        field_name = PROGRAM_AREA_IMAGE_FIELDS.get(program.name)
        image_field = getattr(banner, field_name, None) if banner and field_name else None
        program.image_url = image_field.url if image_field else ""

    news_articles = Article.objects.filter(is_published=True).exclude(type=Article.ArticleType.PAGE)

    context = {
        "carousel_images": Images.objects.filter(show_in_carousel=True).exclude(image="").order_by("created_at"),
        "program_areas": program_areas,
        "featured_articles": news_articles.filter(is_feature=True).order_by("-created_at")[:3],
        # Excludes is_feature=True so a feature article isn't shown twice
        # (the doc's "Is Feature: Yes | Is Highlighted: Yes" pattern means
        # most feature articles are also flagged highlighted).
        "highlighted_articles": news_articles.filter(is_highlighted=True, is_feature=False).order_by("-created_at")[:6],
    }
    return render(request, "home/alumni_home.html", context)



def uon_alumni_history(request):
    return render(request, 'home/uon_alumni_history.html')


def uon_alumni_gallery(request):
    images = (
        Images.objects
        .exclude(image="")
        .select_related("article", "chapter", "event", "publication", "in_memoriam")
        .order_by("-created_at")[:60]
    )
    return render(request, 'home/uon_alumni_gallery.html', {"images": images})



def uon_alumni_exec_committee(request):
    executives = Executive.objects.all().order_by('rank')


    context = {
        "executives": executives,

    }
    # print(treasurer)
    return render(request, 'home/uon_alumni_exec_committee.html', context)


def uon_alumni_secretariat(request):
    return render(request, 'home/uon_alumni_secretariat.html', {
        "secretariat_members": Secretariat.objects.all().order_by('rank'),
    })


def uon_alumni_partners(request):
    return render(request, 'home/uon_alumni_partners.html', {
        "partners": Partner.objects.all().order_by('-created_at'),
    })


CORE_VALUE_ITEM_RE = re.compile(r'^\d+\.\s*(?P<name>[^:]+):\s*(?P<description>.+)$')


def _parse_core_values(article):
    """Splits the one cohesive Core Values Article.body (seed_core_content
    stores intro + all six numbered items as one page_key row, newline-
    joined) back into an intro string and a list of {name, description}
    dicts -- so the template can render each value as its own card while
    the DB keeps them as a single row (page_key is unique, so six separate
    rows was never an option)."""
    if not article:
        return "", []
    lines = article.body.split("\n")
    intro, items = lines[0] if lines else "", []
    for line in lines[1:]:
        match = CORE_VALUE_ITEM_RE.match(line)
        if match:
            items.append({"name": match.group("name").strip(), "description": match.group("description").strip()})
    return intro, items


def uon_alumni_mission_vision(request):
    # Foundations/Motto/Vision/Mission/Core Values are seeded (docs/data/core.txt,
    # seed_core_content) as five Article rows keyed on page_key -- fetched by
    # name, not queryset order, since Article has no order field and there are
    # only ever these five fixed sections.
    core_articles = {
        article.page_key: article
        for article in Article.objects.filter(page_key__in=[
            Article.PageKey.FOUNDATIONS, Article.PageKey.MOTTO, Article.PageKey.VISION,
            Article.PageKey.MISSION, Article.PageKey.CORE_VALUES,
        ])
    }
    core_values_article = core_articles.get(Article.PageKey.CORE_VALUES)
    core_values_intro, core_values_items = _parse_core_values(core_values_article)

    return render(request, 'home/uon_alumni_mission_vision.html', {
        "foundations": core_articles.get(Article.PageKey.FOUNDATIONS),
        "motto_vision_mission": [
            article for article in [
                core_articles.get(Article.PageKey.MOTTO),
                core_articles.get(Article.PageKey.VISION),
                core_articles.get(Article.PageKey.MISSION),
            ] if article
        ],
        "core_values_article": core_values_article,
        "core_values_intro": core_values_intro,
        "core_values_items": core_values_items,
    })


def standing_page(request, page_key, slug=None, pk=None):
    """Generic renderer for the nav's remaining standing pages (Categories
    & Benefits, Alumni Digital ID, Corporates, Notable Alumni, AGM, Consultancy
    & Training, Terms, Privacy, Shop) -- one route + template instead of
    nine near-identical ones. Makes every one of those links a real,
    working page today: it shows the matching Article(type=page) once an
    editor writes one, and an honest "being prepared" placeholder until
    then, rather than a 404 or a dead href="". Association content
    decisions (e.g. whether Shop ships at all) stay open; the URL not
    existing was never the actual blocker.

    slug/pk (2026-08-21): ONLY ever populated by the digital-id-specific
    URL (apps/home/urls.py's "alumni_digital_id_apply" route) -- every
    other standing page, and the bare /page/digital-id/ URL itself,
    reaches this view with both None and skips the block below entirely.
    This is deliberately the SAME page/view/template as the plain
    informational one, not a separate page under /profile/.../ -- the
    Alumni Digital ID application form lives here because that's where
    it was asked to live. The navbar's "Alumni Digital ID" link
    (context_processors.py's url_alumni_card) already points straight at
    this slug/pk URL for a signed-in alumnus, so the form is front-facing
    on arrival -- no CTA button/click-through to a second URL first.
    """
    # alumni-card was this page_key's value before the 2026-08-21 rename
    # to digital-id -- redirect permanently rather than let the old URL
    # keep quietly resolving to the generic "being prepared" placeholder
    # forever (bookmarks, browser history/autocomplete, and anything
    # else still pointing at it otherwise never gets corrected).
    if page_key == "alumni-card":
        if slug and pk:
            return redirect("home:alumni_digital_id_apply", slug=slug, pk=pk, permanent=True)
        return redirect("home:standing_page", page_key="digital-id", permanent=True)

    article = Article.objects.filter(
        type=Article.ArticleType.PAGE, page_key=page_key, is_published=True
    ).first()
    label = dict(Article.PageKey.choices).get(page_key, page_key.replace("-", " ").title())
    context = {
        "article": article,
        "page_label": label,
        "page_key": page_key,
    }

    if page_key == "digital-id" and slug and pk:
        if not request.user.is_authenticated:
            from django.contrib.auth.views import redirect_to_login
            return redirect_to_login(request.get_full_path())

        alumni = get_object_or_404(AlumniProfile, slug=slug, pk=pk, user=request.user)

        if request.method == "POST":
            form = AlumniDigitalIDApplicationForm(request.POST, request.FILES, instance=alumni)
            if form.is_valid():
                form.instance.digital_id_active = False
                form.save()
                messages.success(request, "Photo submitted -- your Alumni Digital ID will update once the Secretariat approves it.")
                return redirect(alumni.get_absolute_url())
        else:
            form = AlumniDigitalIDApplicationForm(instance=alumni)

        context["alumni"] = alumni
        context["form"] = form

    return render(request, 'home/standing_page.html', context)


class PublicationListView(ListView):
    """Backs both 'Downloads' (all public publications) and 'News
    Letters' (?category=newsletter) -- same query, one filter param, so
    the newsletter archive isn't a second view to keep in sync."""
    model = Publication
    template_name = "home/publication_list.html"
    context_object_name = "publications"
    paginate_by = 20

    def get_queryset(self):
        qs = Publication.objects.filter(visibility=Publication.Visibility.PUBLIC).exclude(file="")
        category = self.request.GET.get("category")
        if category:
            qs = qs.filter(category=category)
        return qs.order_by("-document_date")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["selected_category"] = self.request.GET.get("category", "")
        context["categories"] = Publication.Category.choices
        return context


class JobPostingListView(ListView):
    """'Careers' -- 1.6 sells this as the student tier's primary draw
    (todo.md C.7); nominally members-only per that plan, but membership
    gating isn't built into any view yet (that's Phase 1.2/1.6 dashboard
    territory), so this is public for now like the rest of tonight's
    pages. Flagging rather than quietly deciding access control here."""
    model = JobPosting
    template_name = "home/job_posting_list.html"
    context_object_name = "job_postings"
    paginate_by = 20

    def get_queryset(self):
        return JobPosting.objects.filter(
            is_approved=True, expires_on__gte=timezone.now().date()
        ).order_by("-created_at")


class ArticleListView(ListView):
    """News/features/notices -- 'page' type Articles are standing-page
    copy (History/Donate/...), fetched by page_key elsewhere, never
    listed here."""
    model = Article
    template_name = "home/article_list.html"
    context_object_name = "articles"
    paginate_by = 10

    def get_queryset(self):
        return (
            Article.objects.filter(is_published=True)
            .exclude(type=Article.ArticleType.PAGE)
            .order_by("-created_at")
        )


class ArticleDetailView(DetailView):
    model = Article
    template_name = "home/article_detail.html"
    context_object_name = "article"

    def get_queryset(self):
        return Article.objects.filter(is_published=True).exclude(type=Article.ArticleType.PAGE)

    def get_context_data(self, **kwargs):
        # import_verified_history.py (and the retired import_chosen_
        # articles.py) append "References:"/"Editor's Note:" to body as
        # trailing plain-text sections, so the sourcing trail survives
        # the import -- but rendering article.body raw put those straight
        # into the public article text via {{ article.body|linebreaks }},
        # bloating the card and showing internal fact-check flags
        # ([VERIFY: ...]) to visitors. Split here so the template can
        # show the narrative + a small, de-emphasized References line;
        # Editor's Note is intentionally dropped from the public page --
        # it's an internal QA note, not reader-facing content -- while
        # staying in the stored body for whoever edits this in the admin.
        context = super().get_context_data(**kwargs)
        body = context["article"].body or ""
        body_main, _, rest = body.partition("\n\nReferences:\n")
        references, _, _editor_note = rest.partition("\n\nEditor's Note:\n")
        context["article_body_main"] = body_main
        context["article_references"] = references
        return context


class EventListView(ListView):
    """The 'UoN Alumni Walk' page -- scoped to event_type=WALK.
    Workshop/conference/forum/training (todo.md 0.3b's addition to
    Event) get their own listing when something routes to them; nothing
    does yet, so they're deliberately excluded here rather than mixed
    into the Walk page."""
    model = Event
    template_name = "home/walk_list.html"
    context_object_name = "events"
    paginate_by = 12

    def get_queryset(self):
        return Event.objects.filter(event_type=Event.EventType.WALK).order_by("-created_at")


class EventDetailView(DetailView):
    model = Event
    template_name = "home/walk_detail.html"
    context_object_name = "event"

    def get_queryset(self):
        return Event.objects.filter(event_type=Event.EventType.WALK)


class ChapterListView(ListView):
    model = Chapter
    template_name = "home/chapter_list.html"
    context_object_name = "chapters"

    def get_queryset(self):
        return Chapter.objects.select_related("faculty").order_by("name")


class ChapterDetailView(DetailView):
    model = Chapter
    template_name = "home/chapter_detail.html"
    context_object_name = "chapter"

    def get_object(self, queryset=None):
        # faculty_slug in the URL (present only when Chapter.get_absolute_url()
        # had a faculty to build it from) is decorative -- Chapter.slug is
        # what's actually looked up, same pattern as EmployeeDetailView's
        # unit_slug in apps/staff/views.py.
        return get_object_or_404(Chapter.objects.select_related("faculty"), slug=self.kwargs["slug"])



class QualificationMapMixin:
    """
    Feeds the Faculty -> Qualification options as JSON so the template's
    JS can rebuild the Qualification <select> when Faculty changes.
    """

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # Iterates the SAME select_related("faculty") queryset
        # AlumniProfileForm.__init__ already set on this field (dodging
        # the N+1 from Qualification.__str__ touching self.faculty --
        # 273 rows), rather than a third fresh query over the same data.
        # This still costs 2 Qualification queries, not 1: Django's
        # ModelChoiceIterator calls queryset.iterator() for any field
        # queryset that isn't prefetch_related (only select_related
        # here), and .iterator() is a streaming mode that never reads or
        # populates _result_cache -- so the widget's own <option> render
        # unavoidably re-queries once more, however this one's read.
        # Nowhere near the N+1 it replaced, so left as the practical
        # floor rather than restructuring around .choices to chase the
        # last query (2026-08-12 audit).
        qualification_map = {}
        for qualification in context["form"].fields["qualification"].queryset:
            qualification_map.setdefault(str(qualification.faculty_id), []).append(
                {"value": qualification.id, "label": qualification.name}
            )
        context["qualification_map"] = qualification_map
        return context


class MpesaEligibilityMixin:
    """
    Feeds which MembershipTier ids DON'T allow M-Pesa (tier.fee above
    MembershipTier.MPESA_FEE_CEILING) so the template's JS can disable
    that option client-side when an ineligible tier is picked. Purely a
    UX nicety -- the form's clean() is the actual, authoritative gate;
    this just avoids a round-trip for a combination that's guessable
    upfront.
    """

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["non_mpesa_tier_ids"] = list(
            MembershipTier.objects.filter(fee__gt=MembershipTier.MPESA_FEE_CEILING).values_list("id", flat=True)
        )
        return context


class AlumniRegisterView(MpesaEligibilityMixin, QualificationMapMixin, LoginRequiredMixin, CreateView):
    """
    One-time alumni onboarding. The login/signup adapter sends every
    user without an AlumniProfile here (apps/user/adapter.py); once
    registered, this view redirects to the home page for any further
    visits (see dispatch()).
    """
    model = AlumniProfile
    form_class = AlumniRegistrationForm
    template_name = "home/uon_alumni_register.html"

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and hasattr(request.user, "alumni_profile"):
            return redirect("home:uon_alumni_home")
        return super().dispatch(request, *args, **kwargs)

    def get_initial(self):
        # Pre-select the tier a "Subscribe" click on snippets/tiers.html
        # came from (2026-08-19, ?tier=<pk> on the link) -- not
        # validated against MembershipTier here since it's only ever
        # used as a ModelChoiceField initial value: an invalid/tampered
        # id just renders with nothing pre-selected, and the real
        # validation still happens in form_valid() via
        # form.cleaned_data["membership_tier"] regardless of how the
        # form got here.
        initial = super().get_initial()
        tier_id = self.request.GET.get("tier")
        if tier_id:
            initial["membership_tier"] = tier_id

        # Pre-fill name from what Google already gave the adapter
        # (apps/user/adapter.py's _ensure_profile(), UserProfile.given_name/
        # family_name) -- 2026-08-19, this user reaches this form having
        # JUST signed in with Google, so retyping a name it already has
        # is pure friction. Deliberately NOT pre-filling the form's own
        # `email` field the same way: that field is explicitly an
        # ALTERNATE address ("separate from your Google login email" --
        # see its help_text in apps/home/forms.py), so seeding it with
        # the Google login email would be wrong, not just redundant.
        profile = getattr(self.request.user, "profile", None)
        if profile:
            if profile.given_name:
                initial["first_name"] = profile.given_name
            if profile.family_name:
                initial["surname"] = profile.family_name
        return initial

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        # Attach the registrant to the (unsaved) instance BEFORE validation.
        # CreateView otherwise passes no instance at all, so ModelForm builds
        # a bare AlumniProfile() with user_id None, and
        # AlumniProfileForm.clean_phone_mobile's self-exclusion --
        # `if self.instance.user_id: owner = owner.exclude(...)` -- has
        # nothing to exclude. A registrant whose User.phone was already set
        # was then told their OWN number belonged to another account.
        #
        # _state.adding stays True on an unsaved instance, so __init__'s
        # prefill branch is still correctly skipped and get_initial above
        # keeps seeding the form.
        kwargs["instance"] = AlumniProfile(user=self.request.user)
        return kwargs

    def form_valid(self, form):
        # Wrapped in one transaction (2026-08-27) -- a real registration
        # hit a mid-request crash between AlumniProfile.save() and the
        # Payment.objects.create() below (the pre-fix Neon pooler/server-
        # side-cursor bug), and because none of this was atomic, the
        # profile stayed committed while the Membership/Payment never
        # existed: an alumnus permanently stuck at "payment pending" with
        # nothing to confirm, since AlumniRegisterView.dispatch() sends
        # anyone who already has an alumni_profile away from this view
        # and they can never retry it. All-or-nothing now -- if anything
        # in here fails, nothing commits, and the user just resubmits
        # the same form.
        with transaction.atomic():
            # Redundant now that get_form_kwargs attaches the user, but left
            # in place deliberately: it is the assignment allauth-era callers
            # and any future non-CreateView path would still rely on.
            form.instance.user = self.request.user
            response = super().form_valid(form)

            # DPA 2019 consent: form.privacy_consent already gated submission
            # (required=True), so reaching here means it was checked. Stamp
            # when and against which version -- never inferred, never
            # backdated, and never overwritten on a later profile edit (this
            # view only runs once, at registration).
            from apps.user.models import CURRENT_PRIVACY_NOTICE_VERSION
            profile = self.request.user.profile
            profile.consent_given_at = timezone.now()
            profile.privacy_notice_version = CURRENT_PRIVACY_NOTICE_VERSION
            profile.save(update_fields=["consent_given_at", "privacy_notice_version"])

            # Only records the request -- membership number/tier assignment,
            # renewal, upgrading, and everything under #Issued Items happen
            # in the Membership Admin site once a Secretariat member confirms
            # the payment (see PaymentAdmin.mark_completed in apps/home/admin.py).
            # Membership created first so Payment.membership can link directly
            # to it -- installment payments need that (apps/home/models.py's
            # record_installment_payment); a lump-sum "Once" payment still
            # covers the full tier.fee in one shot, same as before.
            tier = form.cleaned_data["membership_tier"]
            frequency = form.cleaned_data["payment_frequency"]
            amount = form.cleaned_data.get("installment_amount") or tier.fee
            membership = services.assign_membership_tier(self.request.user, tier, payment_frequency=frequency)
            payment = Payment.objects.create(
                alumni=self.object,
                membership=membership,
                membership_tier=tier,
                amount=amount,
                payment_method=form.cleaned_data["payment_method"],
            )
            initiate_payment(payment)

            alumni_profile_id = self.object.pk
            transaction.on_commit(
                lambda: async_task("apps.home.tasks.send_alumni_registration_confirmation", alumni_profile_id)
            )

        messages.success(self.request, "Welcome! Your alumni profile is complete.")
        return response

    def get_success_url(self):
        return self.object.get_absolute_url()


class AlumniProfileDetailView(LoginRequiredMixin, DetailView):
    """
    Members-only alumni profile page (2026-09-01, qa_500_report #6)
    -- mirrors staff's EmployeeDetailView, which carries a gate of
    its own. This was a bare DetailView, so an anonymous visitor
    holding a profile URL could read a member's contact details and
    membership standing.

    LoginRequiredMixin is the gate, so any authenticated account
    reaches it -- including staff and student accounts, whose
    sessions span every subdomain via SESSION_COOKIE_DOMAIN. That is
    precisely why the sensitive fields below are scoped to
    owner-or-admin rather than to "anyone logged in".
    Personal fields live on UserProfile/User now, not AlumniProfile
    (docs/rebuild-schema.md), and membership is its own model — the
    template reads through alumni.user.profile.* and the
    current_membership context var added here, not delegation properties
    on AlumniProfile (todo.md guiding decision).
    """
    model = AlumniProfile
    template_name = "home/alumni_detail.html"
    context_object_name = "alumni"

    def get_object(self, queryset=None):
        return get_object_or_404(
            AlumniProfile.objects.select_related("user", "user__profile"),
            is_active=True, pk=self.kwargs["pk"],
        )

    def get_context_data(self, **kwargs):
        from allauth.account.models import EmailAddress

        context = super().get_context_data(**kwargs)
        # Two rows, not one (2026-09-01): current_membership is what the
        # member actually holds and drives the standing badge, while a
        # renewal awaiting Secretariat confirmation is a separate PENDING
        # row that the awaiting-confirmation panel renders. current_for()
        # returned whichever was newer, so a Gold Life Member who asked
        # to renew showed as holding the unconfirmed tier.
        current_membership = Membership.objects.current_active_for(self.object.user)
        context["current_membership"] = current_membership
        context["pending_membership"] = (
            Membership.objects
            .filter(user=self.object.user, status=Membership.Status.PENDING)
            .order_by("-created_at")
            .first()
        )
        # Owner or admin only (qa_500_report #6): an alternate e-mail
        # address is contact PII, not directory information, so it is
        # kept out of the context entirely for anyone else rather than
        # merely hidden in the template. Computed here in Python, not as
        # a template {% if %} with parentheses -- Django's {% if %} tag
        # doesn't support grouping parens at all (confirmed: `{% if a
        # and (b or c) %}` raises TemplateSyntaxError, not a silent
        # misparse), which is exactly what broke this page with a 500 on
        # every load for a few minutes on 2026-08-27 after a first
        # attempt used that syntax directly in the template.
        viewer = self.request.user
        is_owner_or_admin = viewer.is_authenticated and (
            viewer == self.object.user or viewer.is_staff or viewer.is_superuser
        )
        context["is_owner_or_admin"] = is_owner_or_admin
        context["alt_email"] = (
            EmailAddress.objects.filter(user=self.object.user, primary=False).first()
            if is_owner_or_admin else None
        )
        # Only what this member actually has -- not the full tier matrix
        # (that's the separate Categories & Benefits page). Excluded/
        # not-applicable rows would just be a list of things they don't
        # get, which has no place on someone's own profile. Shaped to
        # match snippets/tiers.html's expectations (new_benefits/
        # previous_tier_name on the tier itself, a `tiers` list to loop
        # over) so this page renders through the same shared card
        # component as the public tier comparison and Corporate, instead
        # of a third hand-rolled copy of the same markup.
        # Falls back to the pending tier when there's no ACTIVE membership
        # yet (2026-10-26) -- the benefit list is the same public copy
        # shown on the Categories & Benefits page, so there's no reason to
        # hide it from an owner who has registered and is simply awaiting
        # Secretariat payment confirmation (already flagged separately by
        # the Payment History card's "Awaiting Confirmation" box above).
        benefits_membership = current_membership or context["pending_membership"]
        if benefits_membership:
            tier = benefits_membership.tier
            tier.previous_tier_name = None
            tier.new_benefits = (
                tier.tier_benefits
                .filter(status=TierBenefit.Status.INCLUDED)
                .select_related("benefit")
                .order_by("display_order")
            )
            context["current_membership_tiers"] = [tier]
        return context


class MembershipCategoriesView(TemplateView):
    """Public tier x benefit comparison (2026-08-11) -- the "Categories &
    Benefits" nav link now points here instead of the empty standing_page
    placeholder (see context_processors.py's url_categories_benefits).

    Tiers with no TierBenefit rows at all are excluded rather than shown
    empty -- today that's just Honorary Member (conferred, not purchased;
    the 2026-08-10 tier-audit's source data never covered it, so nothing
    was ever seeded for it). Corporate is queried and rendered separately
    from the individual ladder, not appended as "tier 11" -- it's a
    parallel institutional track per the audit's own rules.
    """
    template_name = "home/membership_categories.html"

    # A tier at or above this many newly-listed benefits renders as a
    # wide (2-per-row, 2-column benefit list) card instead of the
    # default narrow (3-per-row, flex-wrap list) one -- otherwise a
    # 6-11+ item list gets cramped into the same narrow column a 2-item
    # tier fits fine in (2026-08-18). Sits in this tier ladder's actual
    # gap in new-benefit counts (2, 2, 5, 6, 7 | 11, 13, 14, 18) rather
    # than being an arbitrary round number.
    WIDE_CARD_BENEFIT_THRESHOLD = 10

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        included_qs = (
            TierBenefit.objects.filter(status=TierBenefit.Status.INCLUDED)
            .select_related("benefit")
            .order_by("display_order")
        )
        tiers = (
            MembershipTier.objects.filter(is_active=True, tier_benefits__isnull=False)
            .exclude(tier_type="registered")
            .distinct()
            .order_by("fee")
            .prefetch_related(Prefetch("tier_benefits", queryset=included_qs, to_attr="included_benefits"))
        )
        individual_tiers = [t for t in tiers if not t.is_corporate]
        context["individual_tiers"] = individual_tiers
        corporate_tiers = [t for t in tiers if t.is_corporate]
        context["corporate_tiers"] = corporate_tiers

        # Individual tiers are a monotonic ladder by fee (each a superset
        # of the one below, per the 2026-08-10 tier-audit's own design
        # rule) -- showing every tier's FULL benefit list repeats most of
        # it verbatim from the tier below. Instead, diff each tier
        # against the one immediately cheaper: a benefit only counts as
        # "new" if it wasn't there before, OR it was there with a
        # DIFFERENT qualifier (e.g. mentor status upgrading from "mentee"
        # to "mentor" is a real change even though the benefit itself
        # already existed) -- a same-id/same-detail match is genuinely
        # unchanged and gets dropped from this tier's list. tier.name is
        # attached as tier.previous_tier_name so the template can render
        # "Everything in X, plus:"; the cheapest tier has no previous, so
        # it just shows its own list.
        previous_by_id = {}
        for i, tier in enumerate(individual_tiers):
            tier.previous_tier_name = individual_tiers[i - 1].name if i > 0 else None
            tier.new_benefits = [
                tb for tb in tier.included_benefits
                if previous_by_id.get(tb.benefit_id) != tb.detail
            ]
            previous_by_id = {tb.benefit_id: tb.detail for tb in tier.included_benefits}

        # Corporate isn't a rung on the individual ladder, so there's no
        # "previous tier" to diff against -- it just shows its own full
        # benefit list. Setting these here (rather than branching in the
        # template) lets snippets/tiers.html stay ignorant of which track
        # it's rendering.
        for tier in corporate_tiers:
            tier.previous_tier_name = None
            tier.new_benefits = tier.included_benefits

        for tier in individual_tiers + corporate_tiers:
            tier.wide_card = len(tier.new_benefits) >= self.WIDE_CARD_BENEFIT_THRESHOLD

        # Rendered in one shared grid (see membership_categories.html) so
        # Corporate lands in whatever row the individual ladder's last row
        # left open, instead of forcing its own row below.
        context["all_tiers"] = individual_tiers + corporate_tiers

        return context


@login_required
def download_alumni_qr_code(request, slug, pk):
    """Serve this alumni's Alumni Digital ID QR as a downloadable PDF or
    PNG -- mirrors apps.staff.views.download_staff_qr_code almost
    verbatim (same LinkedImage/_is_mobile_request pattern, same
    pdf-vs-png query param, same inline-on-desktop/attachment-on-mobile
    Content-Disposition), duplicated rather than imported cross-app for
    the same reason LinkedImage/_is_mobile_request above are duplicated.

    Two differences from the staff version, both explicit requests
    (2026-08-21): shows the member's own MembershipTier name and
    validity period instead of staff's org unit (there's no equivalent
    "unit" on AlumniProfile), and the tier NAME is used here (not the
    coarser tier_type category apps.qr_manager.views'
    _alumni_verification_context() shows on the public scan-result page)
    -- that page is deliberately vaguer because a stranger's badge scan
    can land on it; this download is only ever reachable by the alumni
    viewing their OWN profile (same ownership check as Edit/Manage/
    Deactivate below), so there's no equivalent reason to hide it here.
    """
    alumni = get_object_or_404(AlumniProfile, slug=slug, pk=pk, user=request.user)

    if not alumni.qr_code_image:
        return HttpResponse("QR code not found", status=404)

    safe_name = slugify(alumni.user.profile.display_name) or "alumni"
    file_format = request.GET.get("format", "pdf").lower()

    if file_format == "png":
        alumni.qr_code_image.open("rb")
        image_bytes = alumni.qr_code_image.read()
        alumni.qr_code_image.close()
        response = HttpResponse(image_bytes, content_type="image/png")
        response["Content-Disposition"] = f'attachment; filename="{safe_name}_qr.png"'
        return response

    current_membership = Membership.objects.current_active_for(alumni.user)
    if current_membership is None:
        tier_name = "No active membership"
        validity_period = "—"
    else:
        tier_name = current_membership.tier.name
        if current_membership.is_lifetime:
            validity_period = "Lifetime Membership"
        elif current_membership.expires_on:
            validity_period = f"Valid until {current_membership.expires_on:%d %b %Y}"
        else:
            validity_period = "—"

    pdf_buffer = io.BytesIO()
    display_name = alumni.user.profile.display_name
    doc = SimpleDocTemplate(
        pdf_buffer,
        pagesize=letter,
        title=f"{display_name} QR Code",
        author="UoN Alumni",
    )
    elements = []

    styles = getSampleStyleSheet()
    styles["Title"].alignment = TA_CENTER

    # Only the dedicated FileField, never the UserProfile.display_photo_url
    # fallback (which can be an external Google CDN URL) -- embedding that
    # would mean a synchronous outbound HTTP fetch inside this request,
    # which the HTML card below doesn't need (a plain <img src> handles an
    # external URL for free) but a PDF embed does. No photo in the PDF
    # simply means no dedicated one has been uploaded yet.
    if alumni.digital_id_photo and alumni.digital_id_active:
        alumni.digital_id_photo.open("rb")
        photo_bytes = io.BytesIO(alumni.digital_id_photo.read())
        alumni.digital_id_photo.close()
        photo_img = RLImage(photo_bytes, width=1.5 * inch, height=1.5 * inch)
        photo_img.hAlign = "CENTER"
        elements.append(photo_img)
        elements.append(Spacer(1, 0.15 * inch))

    elements.append(Paragraph(display_name, style=styles["Title"]))
    elements.append(Spacer(1, 0.12 * inch))

    elements.append(Paragraph(tier_name, style=styles["Title"]))
    elements.append(Spacer(1, 0.06 * inch))

    styles["Normal"].alignment = TA_CENTER
    elements.append(Paragraph(validity_period, style=styles["Normal"]))
    elements.append(Spacer(1, 0.25 * inch))

    alumni.qr_code_image.open("rb")
    qr_bytes = io.BytesIO(alumni.qr_code_image.read())
    alumni.qr_code_image.close()
    qr_code = getattr(alumni, "alumni_qrcode", None)
    if qr_code is not None:
        img = LinkedImage(qr_bytes, width=5 * inch, height=5 * inch, url=qr_code.scan_url)
    else:
        img = RLImage(qr_bytes, width=5 * inch, height=5 * inch)
    img.hAlign = "CENTER"
    elements.append(img)

    if qr_code is not None:
        elements.append(Spacer(1, 0.1 * inch))
        elements.append(Paragraph("Tap the QR code above to open this profile.", style=styles["Normal"]))

    doc.build(elements)

    disposition = "attachment" if _is_mobile_request(request) else "inline"
    response = HttpResponse(pdf_buffer.getvalue(), content_type="application/pdf")
    response["Content-Disposition"] = f'{disposition}; filename="{safe_name}_qr.pdf"'
    return response


@login_required
def download_payment_receipt(request, slug, pk, payment_id):
    """Serve a payment's acknowledgement receipt as a downloadable file.

    STUBBED (2026-08-10): no receipt-generation mechanism exists anywhere
    in this codebase yet -- confirmed nothing under 'receipt'/'reportlab'-
    for-receipts before wiring this up. Per the UX/UI spec's own stop
    condition ("if receipt generation does not already exist, stop and
    ask before adding it"), this deliberately does NOT fabricate PDF
    generation. Returns 501 so the button/URL is real and the template
    never hits NoReverseMatch, but the actual file response is pending
    confirmation of where/how receipts should be produced.
    """
    from django.http import HttpResponse

    alumni = get_object_or_404(AlumniProfile, pk=pk, user=request.user)
    payment = get_object_or_404(Payment, pk=payment_id, alumni=alumni)
    return HttpResponse(
        "Receipt download isn't wired up yet -- pending confirmation of how receipts are generated.",
        status=501,
    )


class AlumniProfileUpdateView(QualificationMapMixin, LoginRequiredMixin, UpdateView):
    """
    Opt-in profile editing. The URL carries slug+pk now (readability --
    matches alumni_detail's pattern), but ownership is still enforced by
    filtering on user=request.user alongside it: someone editing the URL's
    UUID to another member's profile gets a 404, not someone else's form.
    """
    model = AlumniProfile
    form_class = AlumniProfileForm
    template_name = "home/alumni_profile_update.html"

    def get_object(self, queryset=None):
        return get_object_or_404(AlumniProfile, pk=self.kwargs["pk"], user=self.request.user)

    def get_success_url(self):
        return self.object.get_absolute_url()

    def form_valid(self, form):
        response = super().form_valid(form)
        messages.success(self.request, "Profile updated.")
        return response


class AlumniMembershipUpdateView(LoginRequiredMixin, View):
    """
    Request a renewal or a move to a different tier (including a lifetime
    tier). Records the request as a Payment plus a pending Membership row
    (see apps/home/models.py's Membership) -- actually activating it
    (and generating the membership number) happens in the Membership
    Admin site once a Secretariat member confirms the payment (see
    PaymentAdmin.mark_completed in apps/home/admin.py), same as
    registration.

    Restricted to already-paid-up members (2026-08-07): at least one
    ACTIVE or EXPIRED Membership, not just the still-pending one from
    registering. Someone who's never had a payment confirmed has nothing
    to renew/upgrade yet -- enforced here, not just by hiding the navbar
    link (apps/home/context_processors.py), since the URL is guessable.
    """
    template_name = "home/alumni_membership_update.html"

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and not hasattr(request.user, "alumni_profile"):
            return redirect("home:uon_alumni_register")
        if request.user.is_authenticated and hasattr(request.user, "alumni_profile"):
            has_paid_membership = Membership.objects.filter(user=request.user).exclude(
                status=Membership.Status.PENDING
            ).exists()
            if not has_paid_membership:
                messages.info(
                    request,
                    "Your membership is still pending confirmation. You'll be able to renew or "
                    "upgrade here once the Secretariat confirms your first payment.",
                )
                return redirect(request.user.alumni_profile.get_absolute_url())
        return super().dispatch(request, *args, **kwargs)

    def get(self, request, *args, **kwargs):
        alumni = get_object_or_404(AlumniProfile, pk=kwargs["pk"], user=request.user)
        current_membership = Membership.objects.current_active_for(request.user)
        # ?tier=<pk> (2026-08-19, snippets/tiers.html's Subscribe button)
        # wins over the member's current tier when present -- someone
        # who clicked "Subscribe" on a specific card came here to move
        # TO that tier, not to see their existing one pre-selected.
        # Same non-validation reasoning as AlumniRegisterView.get_initial().
        tier_id = request.GET.get("tier") or (current_membership.tier_id if current_membership else None)
        form = MembershipUpdateForm(initial={"membership_tier": tier_id})
        pending_payment = alumni.payments.filter(
            payment_status__in=["pending", "pending_verification"]
        ).order_by("-payment_date").first()
        non_mpesa_tier_ids = list(
            MembershipTier.objects.filter(fee__gt=MembershipTier.MPESA_FEE_CEILING).values_list("id", flat=True)
        )
        return render(request, self.template_name, {
            "alumni": alumni,
            "current_membership": current_membership,
            "form": form,
            "pending_payment": pending_payment,
            "non_mpesa_tier_ids": non_mpesa_tier_ids,
        })

    def post(self, request, *args, **kwargs):
        alumni = get_object_or_404(AlumniProfile, pk=kwargs["pk"], user=request.user)

        # Guard against a second overlapping request: submitting twice
        # (double-click, or coming back before the Secretariat has acted)
        # used to silently create a second pending Membership+Payment pair
        # with nothing to prevent BOTH from later being confirmed --
        # ending up with two simultaneously-active memberships for one
        # person, with current_for() only ever showing the newer one and
        # the older one silently forgotten. Block instead of guessing at
        # what "reuse the existing request" should even mean (change its
        # tier? its amount? that's real business-rule work, not a
        # mechanical fix) -- same reasoning as why 1.3's service layer
        # isn't built yet.
        if Membership.objects.filter(user=request.user, status=Membership.Status.PENDING).exists():
            messages.warning(
                request,
                "You already have a membership request awaiting Secretariat confirmation. "
                "Contact the Secretariat if you need to change it before it's processed.",
            )
            return redirect(alumni.get_membership_update_url())

        form = MembershipUpdateForm(request.POST)

        if not form.is_valid():
            return render(request, self.template_name, {"alumni": alumni, "form": form})

        tier = form.cleaned_data["membership_tier"]
        frequency = form.cleaned_data["payment_frequency"]
        amount = form.cleaned_data.get("installment_amount") or tier.fee
        # Atomic for the same reason as AlumniRegisterView.form_valid()
        # (2026-08-27) -- assign_membership_tier() and Payment.objects.create()
        # used to be two separate un-atomic writes; a crash between them
        # left a PENDING Membership with no Payment behind it, which the
        # dispatch() guard above (line ~875) can't catch since it only
        # checks for an existing PENDING row -- it would just block the
        # member from ever retrying, the same dead-end this fixes.
        with transaction.atomic():
            membership = services.assign_membership_tier(request.user, tier, payment_frequency=frequency)
            payment = Payment.objects.create(
                alumni=alumni,
                membership=membership,
                membership_tier=tier,
                amount=amount,
                payment_method=form.cleaned_data["payment_method"],
            )
            initiate_payment(payment)

        messages.success(request, "Request recorded. Your membership updates once the Secretariat confirms the payment.")
        return redirect(alumni.get_absolute_url())


class AlumniProfileDeleteView(LoginRequiredMixin, View):
    """
    Owner-only profile deactivation with explicit confirmation.
    Deactivating the AlumniProfile does not delete the User account.
    """
    template_name = "home/alumni_profile_delete_confirm.html"

    def get(self, request, *args, **kwargs):
        alumni = get_object_or_404(AlumniProfile, pk=kwargs["pk"], user=request.user)
        return render(request, self.template_name, {"alumni": alumni})

    def post(self, request, *args, **kwargs):
        alumni = get_object_or_404(AlumniProfile, pk=kwargs["pk"], user=request.user)
        alumni.is_active = False
        alumni.save(update_fields=["is_active"])
        messages.success(request, "Your alumni profile has been deactivated.")
        logout(request)
        return redirect("home:uon_alumni_home")


class MembershipAnalyticsView(StaffOrSuperuserRequiredMixin, TemplateView):
    """
    Staff/superadmin-only membership analytics (todo.md 1.9) -- Chart.js
    dashboard over Membership/AlumniProfile/Faculty. Deliberately separate
    from AlumniProfileDetailView's self-service dashboard: this is
    leadership reporting across *all* members, not one member's own view.

    Ships aggregates as JSON in the template context (json_script'd) rather
    than a separate API endpoint -- there is no other consumer yet, and a
    same-request context var is one less moving part than a fetch() round
    trip for data that's cheap to compute per page load at today's scale.
    """
    template_name = "home/membership_analytics.html"

    # Revenue-over-time range filter (2026-10-27) -- real membership
    # history now spans back to the 1970s (legacy import), so the
    # unfiltered monthly trend had 400+ points crammed into one chart.
    # Only scopes the trend chart/table below, not total_revenue or the
    # other charts -- "Total Subscriptions Recorded" stays a true
    # all-time figure regardless of this filter.
    TREND_RANGES = {
        "12m": ("Last 12 Months", relativedelta(months=12)),
        "3y": ("Last 3 Years", relativedelta(years=3)),
        "5y": ("Last 5 Years", relativedelta(years=5)),
        "10y": ("Last 10 Years", relativedelta(years=10)),
        "all": ("All Time", None),
    }
    DEFAULT_TREND_RANGE = "5y"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        trend_range = self.request.GET.get("trend_range", "")
        if trend_range not in self.TREND_RANGES:
            trend_range = self.DEFAULT_TREND_RANGE
        _, trend_delta = self.TREND_RANGES[trend_range]

        by_tier = list(
            Membership.objects.values("tier__name")
            .annotate(count=Count("id"), revenue=Sum("subscription_amount"))
            .order_by("-count")
        )
        by_status = list(
            Membership.objects.values("status")
            .annotate(count=Count("id"), revenue=Sum("subscription_amount"))
            .order_by("-count")
        )
        by_faculty = list(
            Membership.objects.exclude(user__alumni_profile__faculty__isnull=True)
            .values("user__alumni_profile__faculty__faculty_name")
            .annotate(count=Count("id"))
            .order_by("-count")[:10]
        )
        monthly_revenue_qs = Membership.objects.exclude(started_on__isnull=True)
        if trend_delta is not None:
            monthly_revenue_qs = monthly_revenue_qs.filter(
                started_on__gte=timezone.now().date() - trend_delta
            )
        monthly_revenue = list(
            monthly_revenue_qs
            .annotate(month=TruncMonth("started_on"))
            .values("month")
            .annotate(revenue=Sum("subscription_amount"))
            .order_by("month")
        )
        signed_counts = list(
            Membership.objects.values("legacy_signed").annotate(count=Count("id"))
        )

        total_members = Membership.objects.count()

        # Raw per-row breakdowns for the table-view twin beside each chart
        # (todo.md 1.9 follow-up, 2026-08-08) -- a bar/line chart alone can't
        # carry more than one measure at a glance (count *and* revenue *and*
        # share of total), and past ~7 categories a table reads better than
        # a chart anyway. Built from the same querysets above, not a second
        # round-trip to the DB.
        context["tier_table"] = [
            {
                "name": row["tier__name"] or "—",
                "count": row["count"],
                "revenue": row["revenue"] or 0,
                "pct": (row["count"] / total_members * 100) if total_members else 0,
            }
            for row in by_tier
        ]
        status_labels = dict(Membership.Status.choices)
        context["status_table"] = [
            {
                "name": status_labels.get(row["status"], row["status"]),
                "count": row["count"],
                "revenue": row["revenue"] or 0,
                "pct": (row["count"] / total_members * 100) if total_members else 0,
            }
            for row in by_status
        ]
        context["revenue_table"] = [
            {"month": row["month"], "revenue": row["revenue"] or 0}
            for row in monthly_revenue
        ]

        context["chart_data"] = {
            "by_tier": {
                "labels": [row["tier__name"] or "—" for row in by_tier],
                "counts": [row["count"] for row in by_tier],
                "revenue": [float(row["revenue"] or 0) for row in by_tier],
            },
            "by_status": {
                "labels": [status_labels.get(row["status"], row["status"]) for row in by_status],
                "counts": [row["count"] for row in by_status],
            },
            "by_faculty": {
                "labels": [row["user__alumni_profile__faculty__faculty_name"] for row in by_faculty],
                "counts": [row["count"] for row in by_faculty],
            },
            "monthly_revenue": {
                "labels": [row["month"].strftime("%b %Y") for row in monthly_revenue],
                "revenue": [float(row["revenue"] or 0) for row in monthly_revenue],
            },
            "signed_coverage": {
                "signed": next((row["count"] for row in signed_counts if row["legacy_signed"]), 0),
                "unsigned": next((row["count"] for row in signed_counts if not row["legacy_signed"]), 0),
            },
        }
        context["total_members"] = total_members
        context["total_revenue"] = Membership.objects.aggregate(total=Sum("subscription_amount"))["total"] or 0
        context["selected_trend_range"] = trend_range
        context["trend_range_choices"] = [(k, label) for k, (label, _delta) in self.TREND_RANGES.items()]
        return context


def uon_alumni_donate(request):
    return render(request, 'home/uon_alumni_donate.html')


def _students_subdomain_url(request, path):
    """
    Build an absolute URL on the students subdomain, preserving the dev
    port -- same pattern as apps/user/adapter.py's _staff_subdomain_url,
    needed here for the same reason: a bare redirect to `path` while the
    browser is on the main domain never actually switches hosts, so it
    404s against apps.home.urls instead of reaching apps.student.urls.
    """
    domain = settings.SUBDOMAIN_DOMAIN
    host = request.get_host()
    port = f":{host.split(':')[1]}" if ":" in host else ""
    scheme = "https" if request.is_secure() else "http"
    return f"{scheme}://students.{domain}{port}{path}"


def uon_alumni_scholarship(request):
    """Strictly students (2026-08-14) -- applicants must be signed up as
    a Student via the students subdomain first. An already-authenticated
    user missing a Student record goes straight to that registration form
    instead -- no need to re-run the Google handshake, and
    StudentRegisterView re-checks the email domain itself regardless of
    how it was reached. That path stashes this page in the session so the
    user lands back here once they're done, not on some generic landing
    page.

    An anonymous visitor used to be sent straight into the cross-subdomain
    OAuth redirect on GET, with no page ever rendering for them -- fixed
    2026-08-19 (SEO Search Console readiness audit,
    docs/seo-search-console-readiness-2026-08-19.md finding 2.1): this URL
    is in the public sitemap, so an anonymous GET (including Googlebot's)
    now renders this same template with needs_login=True instead --  a
    real 200 page with the eligibility blurb and a manual sign-in link,
    not an automatic bounce to a Google-owned domain. The old
    messages.info() call here never actually reached anyone -- it queued
    a message for display on the NEXT page load, but the next page was
    accounts.google.com, which obviously never rendered our messages
    framework -- so the same text is now inline in the template instead.
    post_login_next is still stashed on this same GET, same as before,
    so a visitor who clicks through and signs in still lands back here.

    Same GET-display/POST-validate/messages.success/redirect pattern as
    uon_alumni_contact_us() below; request.FILES is needed here for
    physical_copy, which uon_alumni_contact_us's form doesn't have.

    department_map feeds the Faculty -> Department cascading dropdown --
    same shape/pattern as QualificationMapMixin's qualification_map
    (this is a function view, not a CBV, so built inline rather than via
    that mixin, but the template JS is the same rebuild-on-change logic).

    Query cost (found via a load-time audit, 2026-08-12 -- this page
    alone was taking 11s+ server-side in production): prefetch_related
    from the Faculty side fetches every Faculty (1 query) plus every
    Department in one batched query (1 more), and that same cached
    queryset is reused below for the faculty field's own <option> list
    instead of a third, separate Faculty.objects.all(). The department
    field still needs its own queryset (Django renders its <option>s
    independently of the JS-driven rebuild, as a no-JS fallback), but
    WITH select_related("faculty") -- Department.__str__ reads
    self.faculty.faculty_name, so without it, rendering that field's
    62 <option> labels fired 62 separate Faculty lookups. That N+1,
    not the map-building query, was almost certainly the real cost.
    """
    if not request.user.is_authenticated:
        request.session["post_login_next"] = request.build_absolute_uri()
        return render(request, 'home/uon_alumni_scholarship.html', {
            "needs_login": True,
            "login_url": _students_subdomain_url(request, "/accounts/google/login/"),
        })

    student = getattr(request.user, "student", None)
    if student is None:
        messages.info(request, "Please complete student sign-up first to apply for the scholarship.")
        request.session["post_login_next"] = request.build_absolute_uri()
        # Plain redirect("student:register") 500s here: reverse() with no
        # urlconf= resolves against apps.home.urls (this view's own
        # urlconf, main/www subdomain), which has no "student" namespace.
        # apps.student.urls (SUBDOMAIN_URLCONFS's 'students' entry,
        # main/settings.py) is used as a ROOT urlconf for that subdomain,
        # not include()'d with a namespace anywhere -- its own
        # app_name = 'student' never actually registers a 'student'
        # namespace to reverse against (confirmed: "student:register"
        # raises NoReverseMatch even with urlconf= pointed straight at
        # it; the unprefixed name resolves fine). Same cross-host issue
        # _students_subdomain_url already handles above for the
        # anonymous-visitor branch.
        student_register_path = reverse("register", urlconf="apps.student.urls")
        return redirect(_students_subdomain_url(request, student_register_path))

    existing_application = ScholarshipApplication.objects.filter(student=student).first()
    if existing_application:
        return render(
            request, 'home/uon_alumni_scholarship.html',
            {"existing_application": existing_application},
        )

    form = ScholarshipApplicationForm(request.POST or None, request.FILES or None)

    # Assign before reading back, not after: ModelChoiceField.queryset's
    # setter calls .all() on whatever it's given, cloning it -- iterate
    # a queryset first and assign it second, and the clone the setter
    # produces starts uncached again regardless. Assigning the
    # still-lazy queryset first and reading it back via the field means
    # this loop and the widget's own render iterate the same object.
    #
    # That object-sharing is *necessary* but only sufficient here
    # because this field carries prefetch_related: Django's
    # ModelChoiceIterator calls queryset.iterator() for any field
    # queryset that isn't prefetch_related, and .iterator() is a
    # streaming mode that never reads or populates _result_cache --
    # so this exact pattern, tried on QualificationMapMixin's
    # select_related-only (no prefetch_related) qualification field,
    # still cost a second query there. Don't copy this pattern onto a
    # select_related-only field expecting the same payoff.
    form.fields["faculty"].queryset = Faculty.objects.prefetch_related("departments").order_by("faculty_name")
    form.fields["department"].queryset = Department.objects.select_related("faculty").order_by("name")

    department_map = {
        str(faculty.id): [
            {"value": department.id, "label": department.name}
            for department in faculty.departments.all()
        ]
        for faculty in form.fields["faculty"].queryset
    }

    if request.method == "POST" and form.is_valid():
        form.instance.student = student
        form.save()
        messages.success(
            request,
            "Thanks for applying -- your scholarship application has been received.",
        )
        return redirect("home:uon_alumni_scholarship")
    return render(request, 'home/uon_alumni_scholarship.html', {"form": form, "department_map": department_map})


def uon_alumni_in_memoriam(request):
    return render(request, 'home/uon_alumni_in_memoriam.html')

def uon_alumni_contact_us(request):
    form = ContactForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        contact_message = form.save()
        _notify_contact_message(contact_message)
        messages.success(request, "Thanks for reaching out — we've received your message.")
        return redirect("home:uon_alumni_contact_us")
    return render(request, 'home/uon_alumni_contact_us.html', {"form": form})


def _notify_contact_message(contact_message):
    """Best-effort email notification. The message is already safely
    persisted as a ContactMessage row regardless of whether this
    succeeds -- EMAIL_BACKEND isn't configured yet (no SMTP settings in
    main/settings.py), so locally/today this will just no-op. Wrapped so
    a delivery failure never turns into a 500 on top of an already-saved
    submission."""
    try:
        send_mail(
            subject=f"[UoNAA Contact] {contact_message.subject or 'New message'}",
            message=f"From: {contact_message.name} <{contact_message.email}>\n\n{contact_message.message}",
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=["alumni@uonbi.ac.ke"],
            fail_silently=True,
        )
    except Exception:
        pass


# ---------------------------------------------------------------------
# "Find my profile" pre-login claim flow (2026-08-20, search-result UX
# reworked 2026-08-21) -- search by email/phone, see a masked preview of
# the match, explicitly request a code, verify it by email, then connect
# the visitor's next Google login to the matched imported User
# (apps.user.adapter.py's pre_social_login()). See docs/todo.md "0.4
# Auth" and the Update Your Details homepage CTA.
#
# ProfileClaimSearchView deliberately reveals match/no-match and a
# masked email/phone/first-name on the search result -- a considered
# relaxation of the original identical-response-either-way design, not
# an oversight. The OTP itself (the actually abusable/costly step) still
# requires a separate explicit action and is still IP-throttled below.
# ---------------------------------------------------------------------

def _client_ip(request):
    """First hop of X-Forwarded-For behind nginx, REMOTE_ADDR in dev --
    same shape as apps/qr_manager/views.py's own _client_ip()."""
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR")


def _resolve_claim_match(email, phone):
    """Returns the single User matching the given email and/or phone, or
    None for zero OR ambiguous matches -- both handled identically by the
    caller, never disclosed which. Checks both User's own columns and the
    secondary EmailAddress/AlumniPhoneNumber rows the legacy import
    created (docs/rebuild-schema.md)."""
    from allauth.account.models import EmailAddress

    email_ids, phone_ids = set(), set()
    if email:
        email_ids |= set(User.objects.filter(email__iexact=email).values_list("pk", flat=True))
        email_ids |= set(EmailAddress.objects.filter(email__iexact=email).values_list("user_id", flat=True))
    if phone:
        phone_ids |= set(User.objects.filter(phone=phone).values_list("pk", flat=True))
        phone_ids |= set(AlumniPhoneNumber.objects.filter(phone=phone).values_list("user_id", flat=True))

    if email and phone:
        candidates = email_ids & phone_ids
    else:
        candidates = email_ids or phone_ids

    if len(candidates) != 1:
        return None
    return User.objects.filter(pk=candidates.pop()).first()


def _mask_email(email):
    """"jsmith@gmail.com" -> "j***@gmail.com" -- shown on the continue
    page so the visitor can recognize their own address without it being
    fully readable to anyone who lands on that page another way."""
    local, _, domain = email.partition("@")
    if not domain:
        return email
    masked_local = f"{local[0]}***" if local else "***"
    return f"{masked_local}@{domain}"


def _mask_phone(phone):
    """"+254712345678" -> "*******5678" -- same masking intent as
    _mask_email, for the search-result preview card."""
    digits = str(phone)
    if len(digits) <= 4:
        return "*" * len(digits)
    return "*" * (len(digits) - 4) + digits[-4:]


class ProfileClaimSearchView(View):
    """Step 1, in two parts, modeled on a SaaS password-reset flow
    (2026-08-21) -- search shows a masked preview of the matched record
    inline so the visitor can confirm it's really them before a code gets
    sent, rather than the original design's single identical response
    for every search regardless of match. This is a deliberate relaxation
    of that enumeration-blind stance: match/no-match is now visible, and
    a masked email/phone/first-name is shown on a match. Still bounded --
    never the FULL email/phone, and the actual OTP send (the expensive,
    abusable step) only happens on the separate "send_code" action below,
    which reads who to send to from the SERVER-SIDE session, never from
    a client-supplied id, so a tampered hidden field can't redirect a
    code to the wrong inbox.
    """
    template_name = "home/uon_alumni_claim_search.html"
    IP_THROTTLE_WINDOW_MINUTES = 15
    IP_THROTTLE_MAX_REQUESTS = 8
    PREVIEW_SESSION_MINUTES = 10

    def get(self, request, *args, **kwargs):
        expires_raw = request.session.get("claim_preview_expires")
        if not expires_raw or timezone.now() >= datetime.fromisoformat(expires_raw):
            request.session.pop("claim_preview_user_id", None)
            request.session.pop("claim_preview_expires", None)
            return render(request, self.template_name, {"form": ProfileClaimSearchForm()})

        match_preview = None
        user_id = request.session.get("claim_preview_user_id")
        if user_id:
            matched_user = User.objects.filter(pk=user_id).first()
            if matched_user is not None:
                match_preview = self._build_preview(matched_user)

        return render(request, self.template_name, {
            "form": ProfileClaimSearchForm(), "searched": True, "match_preview": match_preview,
        })

    def post(self, request, *args, **kwargs):
        if request.POST.get("action") == "send_code":
            return self._send_code(request)
        return self._search(request)

    @staticmethod
    def _build_preview(matched_user):
        profile = getattr(matched_user, "profile", None)
        return {
            "given_name": profile.given_name if profile else "",
            "masked_email": _mask_email(matched_user.email),
            "masked_phone": _mask_phone(matched_user.phone) if matched_user.phone else "",
        }

    def _search(self, request):
        form = ProfileClaimSearchForm(request.POST)
        if not form.is_valid():
            return render(request, self.template_name, {"form": form})

        ip_address = _client_ip(request)
        recent_count = ProfileClaimVerification.objects.filter(
            ip_address=ip_address,
            created_at__gte=timezone.now() - timedelta(minutes=self.IP_THROTTLE_WINDOW_MINUTES),
        ).count()
        if ip_address and recent_count >= self.IP_THROTTLE_MAX_REQUESTS:
            messages.error(request, "Too many attempts from your network. Please try again shortly.")
            return render(request, self.template_name, {"form": form})

        email = form.cleaned_data.get("email")
        phone = form.cleaned_data.get("phone")
        matched_user = _resolve_claim_match(email, phone)

        # Redirect (PRG), not a direct render, for BOTH outcomes -- so a
        # page refresh after searching just re-GETs this same state from
        # the session below, never a "confirm resubmission" browser
        # prompt that could re-run the search or, worse, re-POST
        # send_code (2026-08-21).
        request.session["claim_preview_user_id"] = str(matched_user.pk) if matched_user else ""
        request.session["claim_preview_expires"] = (
            timezone.now() + timedelta(minutes=self.PREVIEW_SESSION_MINUTES)
        ).isoformat()
        return redirect("home:uon_alumni_claim_search")

    def _send_code(self, request):
        user_id = request.session.get("claim_preview_user_id")
        expires_raw = request.session.get("claim_preview_expires")
        if not user_id or not expires_raw or timezone.now() >= datetime.fromisoformat(expires_raw):
            request.session.pop("claim_preview_user_id", None)
            request.session.pop("claim_preview_expires", None)
            messages.error(request, "Your search has expired. Please search again.")
            return redirect("home:uon_alumni_claim_search")

        matched_user = User.objects.filter(pk=user_id).first()
        if matched_user is None:
            return redirect("home:uon_alumni_claim_search")

        # The visitor's channel pick is a client-supplied POST value, so
        # it's re-validated against what's ACTUALLY on file for
        # matched_user rather than trusted outright -- same reasoning as
        # this view reading who-to-send-to from the server-side session,
        # never a client-supplied id (see the class docstring). Falls
        # back to email whenever phone wasn't actually requested, or was
        # requested but isn't on file.
        requested_channel = request.POST.get("channel")
        if requested_channel == ProfileClaimVerification.Channel.PHONE and matched_user.phone:
            channel = ProfileClaimVerification.Channel.PHONE
        else:
            channel = ProfileClaimVerification.Channel.EMAIL

        ip_address = _client_ip(request)
        existing = ProfileClaimVerification.objects.filter(
            user=matched_user,
            status=ProfileClaimVerification.Status.PENDING,
            expires_at__gt=timezone.now(),
        ).first()
        if existing is not None:
            claim = existing
        else:
            claim = ProfileClaimVerification.objects.create(
                user=matched_user, ip_address=ip_address, channel=channel,
            )
            raw_code = ProfileClaimVerification.generate_code()
            claim.set_code(raw_code)
            claim.save(update_fields=["code_hash"])
            task_name = (
                "apps.home.tasks.send_profile_claim_otp_phone"
                if claim.channel == ProfileClaimVerification.Channel.PHONE
                else "apps.home.tasks.send_profile_claim_otp_email"
            )
            transaction.on_commit(
                lambda: async_task(task_name, str(claim.pk), raw_code)
            )

        request.session.pop("claim_preview_user_id", None)
        request.session.pop("claim_preview_expires", None)
        request.session["claim_pending_id"] = str(claim.pk)
        return redirect("home:uon_alumni_claim_verify")


class ProfileClaimVerifyView(View):
    """Step 2: enter the 6-digit code. A real wrong code and a phantom
    (unmatched) row produce the exact same error -- check_code() on an
    empty code_hash cleanly returns False, so no special-casing needed."""
    template_name = "home/uon_alumni_claim_verify.html"

    def get(self, request, *args, **kwargs):
        claim_id = request.session.get("claim_pending_id")
        if not claim_id:
            return redirect("home:uon_alumni_claim_search")
        claim = ProfileClaimVerification.objects.filter(pk=claim_id).first()
        sent_via_phone = bool(claim and claim.channel == ProfileClaimVerification.Channel.PHONE)
        return render(request, self.template_name, {
            "form": ProfileClaimCodeForm(), "sent_via_phone": sent_via_phone,
        })

    def post(self, request, *args, **kwargs):
        claim_id = request.session.get("claim_pending_id")
        if not claim_id:
            return redirect("home:uon_alumni_claim_search")

        form = ProfileClaimCodeForm(request.POST)
        if not form.is_valid():
            return render(request, self.template_name, {"form": form})

        claim = ProfileClaimVerification.objects.filter(pk=claim_id).first()
        generic_error = "That code is incorrect or has expired. Please try again or request a new one."

        if claim is None or claim.is_expired:
            request.session.pop("claim_pending_id", None)
            messages.error(request, generic_error)
            return redirect("home:uon_alumni_claim_search")

        if claim.is_locked_out:
            messages.error(request, generic_error)
            return render(request, self.template_name, {"form": form})

        claim.attempts += 1
        claim.save(update_fields=["attempts"])

        if not (claim.user_id and claim.check_code(form.cleaned_data["code"])):
            form.add_error("code", generic_error)
            return render(request, self.template_name, {"form": form})

        claim.status = ProfileClaimVerification.Status.VERIFIED
        claim.verified_at = timezone.now()
        claim.save(update_fields=["status", "verified_at"])

        # A correct code on the phone channel is a real proof of control
        # over that number (2026-09-04) -- User.phone_verified exists
        # for exactly this and was otherwise only ever going to be set by
        # 0.4's not-yet-built phone-login backend. Not gated on anything
        # today (admin display/filter only), so setting it here is a
        # pure completeness fix, not a behaviour change.
        if claim.channel == ProfileClaimVerification.Channel.PHONE and not claim.user.phone_verified:
            claim.user.phone_verified = True
            claim.user.save(update_fields=["phone_verified"])

        request.session.pop("claim_pending_id", None)
        request.session["claim_verification_id"] = str(claim.pk)
        request.session["claim_verified_expires"] = (timezone.now() + timedelta(minutes=20)).isoformat()
        return redirect("home:uon_alumni_claim_continue")


class ProfileClaimContinueView(View):
    """Step 3: shows the masked destination address and a Google login
    link. apps.user.adapter.py's pre_social_login() reads the same two
    session keys checked here to connect the next Google login to
    claim.user instead of creating a new account."""
    template_name = "home/uon_alumni_claim_continue.html"

    def get(self, request, *args, **kwargs):
        claim_id = request.session.get("claim_verification_id")
        expires_raw = request.session.get("claim_verified_expires")
        if not claim_id or not expires_raw:
            return redirect("home:uon_alumni_claim_search")

        expires_at = datetime.fromisoformat(expires_raw)
        if timezone.now() >= expires_at:
            request.session.pop("claim_verification_id", None)
            request.session.pop("claim_verified_expires", None)
            messages.error(request, "Your verification has expired. Please search again.")
            return redirect("home:uon_alumni_claim_search")

        claim = ProfileClaimVerification.objects.filter(
            pk=claim_id, status=ProfileClaimVerification.Status.VERIFIED,
        ).select_related("user").first()
        if claim is None:
            return redirect("home:uon_alumni_claim_search")

        return render(request, self.template_name, {"masked_email": _mask_email(claim.user.email)})


class PhoneLoginRequestView(View):
    """Step 1 of phone-as-login (todo.md 0.4, 2026-09-07) -- a phone number
    is a real, parallel credential on templates/account/login.html, shown
    next to "Continue with Google" so a visitor can pick either, not an
    account-recovery detour. A correct code here logs the visitor in
    directly (apps.user.backends.PhoneOTPBackend), no Google involved at
    any point. Same IP-throttle/generic-response shape as
    ProfileClaimSearchView's send_code -- match/no-match is never
    disclosed here (stricter than the claim search's masked-preview
    relaxation: this flow logs someone in, not just previews a record)."""

    IP_THROTTLE_WINDOW_MINUTES = 15
    IP_THROTTLE_MAX_REQUESTS = 8

    def post(self, request, *args, **kwargs):
        next_url = request.POST.get("next", "")
        form = PhoneLoginRequestForm(request.POST)
        if not form.is_valid():
            messages.error(request, "Enter a valid phone number.")
            return redirect(self._login_url(next_url))

        ip_address = _client_ip(request)
        recent_count = ProfileClaimVerification.objects.filter(
            ip_address=ip_address,
            purpose=ProfileClaimVerification.Purpose.LOGIN,
            created_at__gte=timezone.now() - timedelta(minutes=self.IP_THROTTLE_WINDOW_MINUTES),
        ).count()
        if ip_address and recent_count >= self.IP_THROTTLE_MAX_REQUESTS:
            messages.error(request, "Too many attempts from your network. Please try again shortly.")
            return redirect(self._login_url(next_url))

        matched_user = _resolve_claim_match(None, form.cleaned_data["phone"])
        claim = ProfileClaimVerification.objects.create(
            user=matched_user, ip_address=ip_address,
            channel=ProfileClaimVerification.Channel.PHONE,
            purpose=ProfileClaimVerification.Purpose.LOGIN,
        )
        if matched_user is not None:
            raw_code = ProfileClaimVerification.generate_code()
            claim.set_code(raw_code)
            claim.save(update_fields=["code_hash"])
            transaction.on_commit(
                lambda: async_task("apps.home.tasks.send_profile_claim_otp_phone", str(claim.pk), raw_code)
            )

        request.session["phone_login_claim_id"] = str(claim.pk)
        request.session["phone_login_next"] = next_url
        messages.info(request, "If that number is on file, we've sent a 6-digit code to it via WhatsApp.")
        return redirect("home:phone_login_verify")

    @staticmethod
    def _login_url(next_url):
        url = reverse("account_login")
        return f"{url}?next={next_url}" if next_url else url


class PhoneLoginVerifyView(View):
    """Step 2 of phone-as-login -- ProfileClaimCodeForm is already generic
    (a bare 6-digit code field), reused as-is. On success, authenticates
    via apps.user.backends.PhoneOTPBackend and logs in directly -- no
    Google redirect, unlike ProfileClaimContinueView above. Reuses the
    SAME adapter.get_login_redirect_url() a Google login would land on
    (staff-onboarding/alumni-registration/student-registration gates all
    apply identically), since this view bypasses allauth's own login
    pipeline entirely and nothing else runs that logic for it."""

    template_name = "home/phone_login_verify.html"

    def get(self, request, *args, **kwargs):
        if not request.session.get("phone_login_claim_id"):
            return redirect("account_login")
        return render(request, self.template_name, {"form": ProfileClaimCodeForm()})

    def post(self, request, *args, **kwargs):
        claim_id = request.session.get("phone_login_claim_id")
        if not claim_id:
            return redirect("account_login")

        form = ProfileClaimCodeForm(request.POST)
        if not form.is_valid():
            return render(request, self.template_name, {"form": form})

        user = authenticate(request, claim_id=claim_id, code=form.cleaned_data["code"])
        if user is None:
            form.add_error(
                "code", "That code is incorrect or has expired. Please try again or request a new one."
            )
            return render(request, self.template_name, {"form": form})

        login(request, user)
        request.session.pop("phone_login_claim_id", None)
        next_url = request.session.pop("phone_login_next", "")

        from allauth.account.adapter import get_adapter
        adapter = get_adapter(request)
        if next_url and adapter.is_safe_url(next_url):
            return redirect(next_url)
        return redirect(adapter.get_login_redirect_url(request))


