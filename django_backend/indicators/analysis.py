"""Module Suivi & Evaluation d'un projet (page suivi_evaluation.html).

Deux onglets, deux approches complementaires :

- Onglet A, "Indicateurs du projet" : les indicateurs DEFINIS par un admin
  (modele Indicator), avec leur valeur sur la periode, la progression vers
  la cible et l'evolution mois par mois. C'est ce qu'on suit pour un bailleur.
- Onglet B, "Analyse automatique" : sans aucune configuration, chaque
  formulaire actif est decrit (activite, sexe, tranches d'age) et chacune de
  ses questions analysee (repartition des reponses, ou moyenne / mediane /
  minimum / maximum). Un bouton "Suivre" transforme une question en
  indicateur pre-rempli : on passe de l'exploration au suivi.

Comme le tableau de bord multi-bailleurs, tout est recalcule depuis les
soumissions a chaque appel, rien n'est stocke : un chiffre affiche ne peut
jamais etre en decalage avec les donnees reelles. Les calculs d'un
indicateur sont ceux de services.py (memes lignes evaluees, meme agregat),
pour qu'un indicateur affiche la meme valeur ici et dans le tableau de bord.

La periode est ici un intervalle de DATES (du ... au ..., bornes incluses,
chacune facultative), et non une fenetre de mois glissants.
"""
import math
import statistics
from collections import Counter
from datetime import date, datetime, timedelta

from django.utils import timezone

from clinical_forms.models import Form
from core.formula_engine import FormulaError, evaluate_formula, validate_formula_syntax
from core.utils import age_at
from indicators.models import Indicator
from indicators.services import (
    NOT_PROVIDED, DashboardError, SubmissionCache, Targets, aggregate, build_rows,
    get_settings, month_key, progress, serialize_indicator, status_for, _band_for,
    _normalize_sex, _to_float,
)

PATIENT_VARIABLES = ("age", "sexe")
NUMERIC_TYPES = {"number", "decimal", "calculated"}
# Questions sans agregat utile : texte libre, dates, medias, simples notes.
IGNORED_TYPES = {"text", "note", "date", "image", "audio", "video", "file", "signature"}
SEX_LABELS = {"F": "Femmes", "M": "Hommes"}


# --- Periode --------------------------------------------------------------

def parse_dates(start, end):
    """Bornes "AAAA-MM-JJ" facultatives -> (date | None, date | None)."""
    def parse(value, label):
        if not value:
            return None
        try:
            return date.fromisoformat(value)
        except ValueError:
            raise DashboardError(f"La date {label} doit être au format AAAA-MM-JJ.")
    start_d, end_d = parse(start, "de début"), parse(end, "de fin")
    if start_d and end_d and start_d > end_d:
        raise DashboardError("La date de début doit précéder la date de fin.")
    return start_d, end_d


def _cache_for(start_d, end_d):
    # Datetimes "naifs" (USE_TZ = False). La date de fin est INCLUSE : on
    # s'arrete au debut du jour suivant.
    low = datetime.combine(start_d, datetime.min.time()) if start_d else None
    high = datetime.combine(end_d + timedelta(days=1), datetime.min.time()) if end_d else None
    return SubmissionCache(low=low, high=high)


def _months_between(first: str, last: str):
    months = [first]
    while months[-1] < last:
        y, m = map(int, months[-1].split("-"))
        months.append(f"{y + (m == 12):04d}-{m % 12 + 1:02d}")
    return months


def _period_months(start_d, end_d, rows_by_form):
    """Mois couverts par la periode, pour une serie mensuelle sans trou (un
    mois sans aucune soumission doit apparaitre a zero, pas disparaitre).
    Sans borne ("Tout"), on part de la premiere soumission vue."""
    seen = sorted({r.month for rows in rows_by_form for r in rows})
    first = month_key(start_d) if start_d else (seen[0] if seen else None)
    last = month_key(end_d) if end_d else (seen[-1] if seen else None)
    if not first or not last:
        return []
    if not end_d:
        last = max(last, month_key(timezone.now().date()))
    return _months_between(first, last)


def _series_months(start_d, end_d, by_month):
    """Comme _period_months, a partir des mois deja vus dans by_month."""
    seen = sorted(by_month)
    first = month_key(start_d) if start_d else (seen[0] if seen else None)
    last = month_key(end_d) if end_d else (seen[-1] if seen else None)
    if not first or not last:
        return []
    if not end_d:  # meme fin que l'onglet A : jusqu'au mois en cours
        last = max(last, month_key(timezone.now().date()))
    return _months_between(first, last)


# --- Onglet A : resultats des indicateurs ----------------------------------

def indicator_results(project, start_d, end_d):
    cfg = get_settings(project)
    threshold = cfg["on_track_threshold"]
    indicators = list(Indicator.objects.filter(project=project).select_related("form"))
    cache = _cache_for(start_d, end_d)
    rows_by_indicator = {i.id: build_rows(i, cache.get(i.form_id), cfg) for i in indicators}
    months = _period_months(start_d, end_d, rows_by_indicator.values())
    sites = list(project.sites.all())

    results = []
    for ind in indicators:
        rows = rows_by_indicator[ind.id]
        by_month_rows = {}
        for r in rows:
            by_month_rows.setdefault(r.month, []).append(r)
        value = aggregate(ind.calculation, rows)
        # Cible de la periode : la cible annuelle ramenee au nombre de mois
        # couverts (indicateur additif), ou le niveau vise tel quel (taux,
        # moyenne...). Meme regle que le tableau de bord.
        target = Targets(ind, sites).over(months) if months else ind.target
        rate = progress(value, target)
        entry = {
            **serialize_indicator(ind),
            "form_name": ind.form.name,
            "value": value,
            "target_period": target,
            "progress": rate,
            "status": status_for(rate, threshold),
            "n": sum(1 for r in rows if r.num),
            "by_month": [{"period": m, "value": aggregate(ind.calculation, by_month_rows.get(m, []))}
                         for m in months],
        }
        if ind.calculation == Indicator.CALC_PERCENTAGE:
            entry["numerator"] = sum(1 for r in rows if r.num)
            entry["denominator"] = sum(1 for r in rows if r.den)
        results.append(entry)
    return {"start": start_d, "end": end_d, "months": months, "threshold": threshold,
            "indicators": results, "computed_at": timezone.now()}


# --- Validation d'un indicateur (expressions et champ agrege) ---------------

def form_fields(form):
    return {f["id"]: f for s in (form.definition or {}).get("sections", [])
            for f in s.get("fields", []) if f.get("id")}


def check_expression(expr, known_ids, label):
    """Syntaxe ET identifiants. Un champ mal orthographie dans une condition
    ferait sinon compter 0 partout sans rien signaler (chaque soumission
    etant ecartee sur erreur) : on le refuse des l'enregistrement."""
    if not expr:
        return None
    error = validate_formula_syntax(expr)
    if error:
        return f"{label} n'est pas valide : {error}"
    try:
        evaluate_formula(expr, {i: "1" for i in known_ids})
    except FormulaError as e:
        return f"{label} n'est pas valide : {e}"
    except (ArithmeticError, ValueError, TypeError):
        pass  # erreur de calcul sur les valeurs factices, pas de syntaxe
    return None


# --- Onglet B : analyse automatique -----------------------------------------

def _options(form, field):
    if field.get("list_name"):
        return ((form.definition or {}).get("choice_lists") or {}).get(field["list_name"]) or []
    return field.get("options") or []


def _is_empty(v):
    return v is None or v == "" or (isinstance(v, list) and not v)


def _distribution(counter, base, declared=None, limit=20):
    """`declared` = options du champ, gardees meme a 0 et dans l'ordre du
    formulaire ; les valeurs inattendues (option supprimee depuis) suivent."""
    cats, seen = [], set()
    for opt in declared or []:
        value = str(opt.get("value"))
        seen.add(value)
        cats.append({"value": value, "label": opt.get("label") or value, "count": counter.get(value, 0)})
    for value, n in counter.most_common():
        if value not in seen:
            cats.append({"value": value, "label": value, "count": n})
    for c in cats:
        c["percent"] = round(100 * c["count"] / base, 1) if base else None
    return cats if declared else cats[:limit]


def _round(x):
    return None if x is None else round(x, 2)


def _nice_step(raw):
    """Pas « rond » (1, 2, 2,5, 5 x 10^n) au moins egal a `raw` : des classes
    20–25, 25–30 se lisent, des classes 21,37–26,84 non."""
    exp = math.floor(math.log10(raw))
    for m in (1, 2, 2.5, 5, 10):
        step = m * 10 ** exp
        if step >= raw:
            return step
    return 10 ** (exp + 1)


def _histogram(numbers):
    """Distribution d'un champ numerique, pour l'histogramme de l'analyse.

    Valeurs entieres sur une petite plage (nombre d'enfants, score 0–10) :
    une barre par valeur, plages vides comprises — un trou dans la
    distribution est une information. Sinon : 4 a 10 classes de largeur
    ronde, bornes [lo, hi[ sauf la derniere, fermee pour inclure le max.
    """
    if not numbers:
        return []
    lo, hi = min(numbers), max(numbers)
    if all(float(x).is_integer() for x in numbers) and hi - lo <= 15:
        counts = Counter(int(x) for x in numbers)
        return [{"lo": v, "hi": v, "count": counts.get(v, 0)} for v in range(int(lo), int(hi) + 1)]
    if lo == hi:
        return [{"lo": _round(lo), "hi": _round(hi), "count": len(numbers)}]
    k = min(10, max(4, math.ceil(math.sqrt(len(numbers)))))
    step = _nice_step((hi - lo) / k)
    start = math.floor(lo / step) * step
    nbins = max(1, math.ceil((hi - start) / step - 1e-9))
    # Un max qui tombe pile sur la borne haute va dans la derniere classe (min ci-dessous).
    bins = [{"lo": _round(start + i * step), "hi": _round(start + (i + 1) * step), "count": 0}
            for i in range(nbins)]
    for x in numbers:
        i = min(int((x - start) // step), nbins - 1)
        bins[i]["count"] += 1
    return bins


def analyse_field(form, field, values):
    ftype = field.get("type")
    if ftype in IGNORED_TYPES:
        return None
    answered = [v for v in values if not _is_empty(v)]
    base = {"field_id": field["id"], "label": field.get("label") or field["id"], "type": ftype,
            "answered": len(answered), "missing": len(values) - len(answered)}

    if ftype == "select_multiple":
        counter = Counter(str(x) for v in answered for x in (v if isinstance(v, list) else [v]))
        # En % des REPONDANTS : le total depasse 100 %, plusieurs choix possibles.
        return {**base, "kind": "categorical", "multiple": True,
                "categories": _distribution(counter, len(answered), _options(form, field))}
    if ftype == "boolean":
        counter = Counter("true" if (v is True or str(v).lower() == "true") else "false" for v in answered)
        declared = [{"value": "true", "label": "Oui"}, {"value": "false", "label": "Non"}]
        return {**base, "kind": "categorical", "categories": _distribution(counter, len(answered), declared)}
    if ftype == "select_one":
        counter = Counter(str(v) for v in answered)
        return {**base, "kind": "categorical",
                "categories": _distribution(counter, len(answered), _options(form, field))}

    numbers = [_to_float(v) for v in answered]
    if ftype == "calculated" and any(x is None for x in numbers):
        # Champ calcule qui produit du texte (ex. tranche d'IMC) : traite
        # comme un champ a choix plutot que d'etre ignore.
        counter = Counter(str(v) for v in answered)
        return {**base, "kind": "categorical", "categories": _distribution(counter, len(answered))}
    if ftype not in NUMERIC_TYPES:
        return None
    numbers = [x for x in numbers if x is not None and math.isfinite(x)]
    stats = {"mean": None, "median": None, "min": None, "max": None}
    if numbers:
        stats = {"mean": _round(statistics.fmean(numbers)), "median": _round(statistics.median(numbers)),
                 "min": _round(min(numbers)), "max": _round(max(numbers))}
    return {**base, "kind": "numeric", **stats, "histogram": _histogram(numbers)}


def auto_analysis(project, start_d, end_d, form_id=None):
    cfg = get_settings(project)
    defs = cfg["age_band_defs"]
    forms = Form.objects.filter(project=project, is_active=True).order_by("created_at")
    if form_id:
        forms = forms.filter(pk=form_id)
    cache = _cache_for(start_d, end_d)

    results = []
    for form in forms:
        subs = cache.get(form.id)
        fields = [f for s in (form.definition or {}).get("sections", [])
                  for f in s.get("fields", []) if f.get("id")]

        by_month = {}
        first_by_patient = {}
        for s in subs:
            m = by_month.setdefault(month_key(s.collected_at), {"submissions": 0, "patients": set()})
            m["submissions"] += 1
            m["patients"].add(s.patient_id)
            # Sexe et age : une fois par PERSONNE (sa premiere soumission de
            # la periode, les soumissions etant triees par date), pas par
            # soumission — une personne vue trois fois ne compte pas triple.
            first_by_patient.setdefault(s.patient_id, s)

        people = list(first_by_patient.values())
        sexes = Counter()
        bands = Counter()
        for s in people:
            p = s.patient
            sex = _normalize_sex(p.sex if p else None)
            sexes[SEX_LABELS.get(sex, NOT_PROVIDED)] += 1
            age = age_at(p.date_of_birth, s.collected_at.date()) if p else None
            bands[_band_for(age, defs) or "nr"] += 1
        declared_bands = [{"value": d["key"], "label": d["label"]} for d in defs]
        if bands.get("nr"):
            declared_bands.append({"value": "nr", "label": NOT_PROVIDED})
        declared_sexes = [{"value": "Femmes", "label": "Femmes"}, {"value": "Hommes", "label": "Hommes"}]
        if sexes.get(NOT_PROVIDED):
            declared_sexes.append({"value": NOT_PROVIDED, "label": NOT_PROVIDED})

        analysed = []
        for f in fields:
            a = analyse_field(form, f, [(s.responses or {}).get(f["id"]) for s in subs])
            if a:
                analysed.append(a)

        results.append({
            "form_id": form.id, "form_name": form.name, "form_type": form.form_type,
            "total_submissions": len(subs),
            "distinct_patients": len(people),
            "by_month": [{"period": p, "submissions": by_month.get(p, {}).get("submissions", 0),
                          "distinct_patients": len(by_month.get(p, {}).get("patients", ()))}
                         for p in _series_months(start_d, end_d, by_month)],
            "by_sex": _distribution(sexes, len(people), declared_sexes),
            "by_age_group": _distribution(bands, len(people), declared_bands),
            "fields": analysed,
        })
    return {"start": start_d, "end": end_d, "forms": results, "computed_at": timezone.now()}
