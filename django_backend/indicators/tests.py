"""Tests du tableau de bord des indicateurs.

Couvrent les erreurs qui fausseraient un chiffre envoye a un bailleur :
pourcentage additionne mois par mois, personne comptee deux fois, fiche
antidatee rangee dans le mauvais mois, patient sans sexe ni age "perdu" du
total, et ventilation des cibles.
"""
from datetime import date, datetime

from django.test import Client, TestCase

from accounts.models import User
from clinical_forms.models import Form
from core.models import AuditLog
from indicators.models import DashboardSettings, Indicator, IndicatorTarget, Site
from patients.models import Patient
from projects.models import Project
from submissions.models import Submission

DEFINITION = {
    "choice_lists": {"sites": [{"value": "abj", "label": "CHU Abidjan"},
                               {"value": "bke", "label": "CHR Bouaké"}]},
    "sections": [{"title": "Dépistage", "fields": [
        {"id": "site", "label": "Site", "type": "select_one", "list_name": "sites"},
        {"id": "resultat", "label": "Résultat", "type": "select_one",
         "options": [{"value": "positif", "label": "Positif"}, {"value": "negatif", "label": "Négatif"}]},
        {"id": "nb", "label": "Nombre", "type": "number"},
    ]}],
}
PERIOD = {"start": "2026-01", "end": "2026-03"}


class DashboardTestBase(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(email="admin@test.ci", password="motdepasse123",
                                              full_name="Admin", role="admin")
        self.client = Client()
        self.client.post("/api/auth/login", {"email": "admin@test.ci", "password": "motdepasse123"},
                         content_type="application/json")
        self.project = Project.objects.create(name="Drépanocytose", main_donor="Recover")
        self.form = Form.objects.create(project=self.project, name="Dépistage", definition=DEFINITION)
        DashboardSettings.objects.create(project=self.project, site_field_id="site")
        self.abj = Site.objects.create(project=self.project, code="abj", name="CHU Abidjan", region="Abidjan")
        self.bke = Site.objects.create(project=self.project, code="bke", name="CHR Bouaké", region="Gbêkê")
        self.awa = self.patient("Awa", "F", date(2000, 5, 1))
        self.yao = self.patient("Yao", "M", date(1960, 1, 1))

    def patient(self, name, sex, dob):
        return Patient.objects.create(project=self.project, first_name=name, last_name="Test",
                                      sex=sex, date_of_birth=dob)

    def submit(self, patient, when, **responses):
        return Submission.objects.create(form=self.form, patient=patient, responses=responses,
                                         collected_at=datetime.fromisoformat(when))

    def indicator(self, **kwargs):
        data = {"project": self.project, "form": self.form, "name": "Personnes dépistées"}
        data.update(kwargs)
        return Indicator.objects.create(**data)

    def dashboard(self, indicator, **params):
        query = {**PERIOD, "indicator_id": indicator.id, **params}
        return self.client.get(f"/api/projects/{self.project.id}/dashboard", query)


class CalculTests(DashboardTestBase):
    def test_fiche_antidatee_comptee_dans_le_mois_de_l_evenement(self):
        """Saisie aujourd'hui, mais collected_at en fevrier : c'est fevrier
        qui doit monter, pas le mois de saisie."""
        ind = self.indicator()
        self.submit(self.awa, "2026-02-14T10:00", site="abj")
        data = self.dashboard(ind).json()
        self.assertEqual([m["value"] for m in data["by_month"]], [0, 1, 0])
        self.assertEqual(data["kpi"]["value"], 1)

    def test_pourcentage_recalcule_sur_la_periode_et_non_additionne(self):
        ind = self.indicator(name="Taux de positivité", calculation="percentage",
                             condition="resultat == 'positif'")
        self.submit(self.awa, "2026-01-10T09:00", site="abj", resultat="positif")
        self.submit(self.awa, "2026-02-10T09:00", site="abj", resultat="positif")
        for _ in range(2):
            self.submit(self.yao, "2026-02-11T09:00", site="bke", resultat="negatif")
        data = self.dashboard(ind).json()
        self.assertEqual([m["value"] for m in data["by_month"]], [100.0, 33.3, None])
        # 2 positifs sur 4 = 50 %, ni 133 % (somme) ni 66,7 % (moyenne).
        self.assertEqual(data["kpi"]["value"], 50.0)
        self.assertEqual(data["by_month"][1]["cumulative"], 50.0)

    def test_personnes_distinctes_non_comptees_deux_fois(self):
        ind = self.indicator(calculation="count_patients")
        self.submit(self.awa, "2026-01-05T09:00", site="abj")
        self.submit(self.awa, "2026-03-05T09:00", site="abj")
        data = self.dashboard(ind).json()
        self.assertEqual([m["value"] for m in data["by_month"]], [1, 0, 1])
        self.assertEqual(data["kpi"]["value"], 1)
        self.assertEqual(data["by_month"][2]["cumulative"], 1)

    def test_somme_d_un_champ(self):
        ind = self.indicator(calculation="sum", value_field_id="nb")
        self.submit(self.awa, "2026-01-05T09:00", site="abj", nb=3)
        self.submit(self.yao, "2026-01-06T09:00", site="abj", nb="2,5")
        self.assertEqual(self.dashboard(ind).json()["kpi"]["value"], 5.5)

    def test_patient_sans_sexe_ni_age_garde_dans_le_total(self):
        ind = self.indicator()
        inconnu = self.patient("Inconnu", None, None)
        self.submit(inconnu, "2026-01-05T09:00", site="abj")
        self.submit(self.awa, "2026-01-05T09:00", site="abj")
        data = self.dashboard(ind).json()
        self.assertEqual(data["kpi"]["value"], 2)
        nr = next(b for b in data["by_age_sex"] if b["age_band"] == "nr")
        self.assertEqual(nr["NR"], 1)
        self.assertEqual(data["age_sex_totals"], {"F": 1, "M": 0, "NR": 1})

    def test_filtre_sexe_et_colonne_exclue(self):
        ind = self.indicator()
        self.submit(self.awa, "2026-01-05T09:00", site="abj")
        self.submit(self.yao, "2026-01-05T09:00", site="abj")
        data = self.dashboard(ind, sexe="F").json()
        self.assertEqual(data["kpi"]["value"], 1)
        abj = next(s for s in data["by_site"] if s["code"] == "abj")
        self.assertEqual((abj["F"], abj["M"]), (1, None))
        # La pyramide ignore le filtre sexe.
        self.assertEqual(data["age_sex_totals"]["M"], 1)

    def test_site_absent_du_formulaire_range_dans_non_renseigne(self):
        ind = self.indicator()
        self.submit(self.awa, "2026-01-05T09:00")
        data = self.dashboard(ind).json()
        self.assertIn("nr", [s["code"] for s in data["by_site"]])
        self.assertEqual(data["by_site_total"]["value"], 1)


class CibleTests(DashboardTestBase):
    def test_cible_annuelle_repartie_par_mois_et_par_site(self):
        ind = self.indicator(target=120)
        data = self.dashboard(ind).json()
        self.assertEqual(data["kpi"]["target"], 30)  # 3 mois x 120/12
        abj = next(s for s in data["by_site"] if s["code"] == "abj")
        self.assertEqual(abj["target"], 15)  # partagee entre 2 sites

    def test_cible_detaillee_remplace_la_part_par_defaut(self):
        ind = self.indicator(target=120)
        IndicatorTarget.objects.create(indicator=ind, site=self.abj, period="2026-01", value=40)
        data = self.dashboard(ind).json()
        # Janvier : 40 (abj) + 5 (bke) ; fevrier et mars : 10 chacun.
        self.assertEqual([m["target"] for m in data["by_month"]], [45, 10, 10])

    def test_cible_d_un_pourcentage_non_cumulee(self):
        ind = self.indicator(calculation="percentage", target=80)
        self.assertEqual(self.dashboard(ind).json()["kpi"]["target"], 80)

    def test_statut_selon_le_seuil(self):
        ind = self.indicator(target=12)  # 3 sur la periode
        for _ in range(3):
            self.submit(self.awa, "2026-01-05T09:00", site="abj")
        self.assertEqual(self.dashboard(ind).json()["kpi"]["status"], "reached")


class ApiTests(DashboardTestBase):
    def test_bailleurs_regroupes_sans_tenir_compte_de_la_casse(self):
        Project.objects.create(name="Paludisme", main_donor=" recover ")
        Project.objects.create(name="Sans financement")
        data = self.client.get("/api/donors").json()
        self.assertEqual(data[0]["name"], "Recover")
        self.assertEqual(len(data[0]["projects"]), 2)
        self.assertEqual(data[-1]["name"], "Sans bailleur")

    def test_export_csv_lisible_par_excel_et_trace(self):
        ind = self.indicator(calculation="percentage", condition="resultat == 'positif'")
        self.submit(self.awa, "2026-01-10T09:00", site="abj", resultat="positif")
        for _ in range(2):
            self.submit(self.yao, "2026-01-10T09:00", site="abj", resultat="negatif")
        response = self.dashboard(ind, format="csv")
        self.assertEqual(response.status_code, 200)
        content = b"".join(response.streaming_content).decode("utf-8")
        self.assertTrue(content.startswith("﻿"))
        self.assertIn("Bailleur;Recover", content)
        self.assertIn("33,3", content)
        self.assertNotIn("33.3", content)
        self.assertTrue(AuditLog.objects.filter(action="export", entity_type="dashboard").exists())

    def test_export_excel(self):
        ind = self.indicator()
        response = self.dashboard(ind, format="xlsx")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(b"".join(response.streaming_content).startswith(b"PK"))

    def test_format_inconnu_refuse(self):
        self.assertEqual(self.dashboard(self.indicator(), format="pdf").status_code, 400)

    def test_mois_invalide_refuse(self):
        self.assertEqual(self.dashboard(self.indicator(), start="2026-13").status_code, 400)

    def test_indicateur_d_un_autre_projet_introuvable(self):
        autre = Project.objects.create(name="Autre")
        autre_form = Form.objects.create(project=autre, name="F", definition=DEFINITION)
        ind = Indicator.objects.create(project=autre, form=autre_form, name="X")
        response = self.client.get(f"/api/projects/{self.project.id}/dashboard",
                                   {**PERIOD, "indicator_id": ind.id})
        self.assertEqual(response.status_code, 404)

    def test_projet_sans_indicateur_renvoie_un_etat_vide(self):
        projet = Project.objects.create(name="Vide")
        data = self.client.get(f"/api/projects/{projet.id}/dashboard").json()
        self.assertIsNone(data["indicator"])

    def test_operateur_ne_peut_pas_creer_d_indicateur(self):
        User.objects.create_user(email="op@test.ci", password="motdepasse123", role="operator")
        op = Client()
        op.post("/api/auth/login", {"email": "op@test.ci", "password": "motdepasse123"},
                content_type="application/json")
        response = op.post(f"/api/projects/{self.project.id}/indicators",
                           {"name": "X", "form_id": self.form.id}, content_type="application/json")
        self.assertEqual(response.status_code, 403)
        # ... mais peut consulter le tableau de bord.
        self.assertEqual(op.get(f"/api/projects/{self.project.id}/dashboard").status_code, 200)

    def test_condition_invalide_refusee_a_la_creation(self):
        response = self.client.post(
            f"/api/projects/{self.project.id}/indicators",
            {"name": "X", "form_id": self.form.id, "condition": "resultat === 'positif'"},
            content_type="application/json")
        self.assertEqual(response.status_code, 400)

    def test_import_des_sites_depuis_le_formulaire(self):
        Site.objects.all().delete()
        response = self.client.post(f"/api/projects/{self.project.id}/sites/import")
        self.assertEqual(response.json()["created"], 2)
        self.assertEqual(Site.objects.get(code="bke").name, "CHR Bouaké")


class SuiviEvaluationTests(DashboardTestBase):
    """Module Suivi & Evaluation : onglet A (resultats par dates, export) et
    onglet B (analyse automatique)."""

    def results(self, **params):
        return self.client.get(f"/api/projects/{self.project.id}/indicators/results",
                               {"start": "2026-01-01", "end": "2026-03-31", **params})

    def test_moyenne_minimum_maximum(self):
        for calc in ("mean", "min", "max"):
            self.indicator(name=calc, calculation=calc, value_field_id="nb")
        self.submit(self.awa, "2026-01-05T09:00", nb=2)
        self.submit(self.yao, "2026-02-05T09:00", nb=7)
        values = {i["name"]: i["value"] for i in self.results().json()["indicators"]}
        self.assertEqual(values, {"mean": 4.5, "min": 2.0, "max": 7.0})

    def test_moyenne_sans_valeur_vaut_vide_et_non_zero(self):
        self.indicator(calculation="mean", value_field_id="nb")
        self.submit(self.awa, "2026-01-05T09:00")
        self.assertIsNone(self.results().json()["indicators"][0]["value"])

    def test_cible_ramenee_a_la_periode_et_serie_sans_trou(self):
        self.indicator(target=120)
        self.submit(self.awa, "2026-02-10T09:00")
        ind = self.results().json()["indicators"][0]
        self.assertEqual(ind["target_period"], 30)  # 3 mois de 120/12
        self.assertEqual([m["value"] for m in ind["by_month"]], [0, 1, 0])

    def test_date_de_fin_incluse(self):
        self.indicator()
        self.submit(self.awa, "2026-03-31T18:00")
        self.assertEqual(self.results().json()["indicators"][0]["value"], 1)

    def test_variables_patient_dans_la_condition(self):
        self.indicator(condition="sexe == 'F' and age < 30")
        self.submit(self.awa, "2026-01-05T09:00")  # femme, 25 ans
        self.submit(self.yao, "2026-01-05T09:00")  # homme
        self.assertEqual(self.results().json()["indicators"][0]["value"], 1)

    def test_export_des_resultats_trace(self):
        self.indicator(calculation="mean", value_field_id="nb")
        self.submit(self.awa, "2026-01-05T09:00", nb=2.5)
        response = self.results(format="csv")
        self.assertEqual(response.status_code, 200)
        content = b"".join(response.streaming_content).decode("utf-8")
        self.assertTrue(content.startswith("﻿"))
        self.assertIn("2,5", content)
        self.assertTrue(AuditLog.objects.filter(action="export", entity_type="project").exists())
        self.assertEqual(self.results(format="pdf").status_code, 400)

    def test_date_invalide_refusee(self):
        self.assertEqual(self.results(start="01/01/2026").status_code, 400)

    def create(self, **body):
        return self.client.post(f"/api/projects/{self.project.id}/indicators",
                                {"name": "X", "form_id": self.form.id, **body},
                                content_type="application/json")

    def test_champ_inconnu_dans_la_condition_refuse(self):
        """Sans ce controle, la faute de frappe ferait compter 0 sans alerte."""
        response = self.create(condition="resultta == 'positif'")
        self.assertEqual(response.status_code, 400)
        self.assertIn("resultta", response.json()["detail"])

    def test_pourcentage_sans_condition_refuse(self):
        self.assertEqual(self.create(calculation="percentage").status_code, 400)

    def test_moyenne_sur_un_champ_non_numerique_refusee(self):
        self.assertEqual(self.create(calculation="mean", value_field_id="resultat").status_code, 400)

    def test_condition_sur_variable_patient_acceptee(self):
        self.assertEqual(self.create(condition="sexe == 'F' and age < 25").status_code, 201)

    def test_analyse_automatique(self):
        form = Form.objects.create(project=self.project, name="Enquête", definition={"sections": [{"fields": [
            {"id": "connait", "label": "Connaît", "type": "boolean"},
            {"id": "poids", "label": "Poids", "type": "decimal"},
            {"id": "symptomes", "label": "Symptômes", "type": "select_multiple",
             "options": [{"value": "fievre", "label": "Fièvre"}, {"value": "toux", "label": "Toux"}]},
            {"id": "remarque", "label": "Remarque", "type": "text"},
        ]}]})
        def sub(p, when, **r):
            Submission.objects.create(form=form, patient=p, responses=r, collected_at=datetime.fromisoformat(when))
        sub(self.awa, "2026-01-05T09:00", connait=True, poids=10, symptomes=["fievre", "toux"], remarque="ok")
        sub(self.awa, "2026-02-05T09:00", connait=False, poids=20, symptomes=["fievre"])
        sub(self.yao, "2026-02-06T09:00", connait=True, poids=30)
        data = self.client.get(f"/api/projects/{self.project.id}/analysis",
                               {"start": "2026-01-01", "end": "2026-03-31", "form_id": form.id}).json()
        f = data["forms"][0]
        self.assertEqual((f["total_submissions"], f["distinct_patients"]), (3, 2))
        self.assertEqual([m["submissions"] for m in f["by_month"]], [1, 2, 0])
        # Une fois par personne : Awa, vue deux fois, ne compte qu'une femme.
        self.assertEqual({c["value"]: c["count"] for c in f["by_sex"]}, {"Femmes": 1, "Hommes": 1})
        fields = {q["field_id"]: q for q in f["fields"]}
        self.assertNotIn("remarque", fields)  # texte libre ignore
        self.assertEqual((fields["poids"]["mean"], fields["poids"]["median"],
                          fields["poids"]["min"], fields["poids"]["max"]), (20, 20, 10, 30))
        oui = next(c for c in fields["connait"]["categories"] if c["value"] == "true")
        self.assertEqual((oui["count"], oui["percent"]), (2, 66.7))
        fievre = next(c for c in fields["symptomes"]["categories"] if c["value"] == "fievre")
        self.assertEqual(fievre["percent"], 100.0)  # % des repondants

    def test_formulaire_archive_absent_de_l_analyse(self):
        self.form.is_active = False
        self.form.save()
        data = self.client.get(f"/api/projects/{self.project.id}/analysis").json()
        self.assertEqual(data["forms"], [])


class HistogrammeTests(TestCase):
    """Histogramme des champs numeriques de l'analyse automatique."""

    def test_entiers_sur_petite_plage_une_barre_par_valeur_trous_compris(self):
        from indicators.analysis import _histogram
        bins = _histogram([1, 1, 3, 4])
        self.assertEqual([(b["lo"], b["count"]) for b in bins], [(1, 2), (2, 0), (3, 1), (4, 1)])

    def test_classes_rondes_et_max_dans_la_derniere(self):
        from indicators.analysis import _histogram
        values = [0.5, 12.3, 20, 47.9, 100]
        bins = _histogram(values)
        self.assertEqual(sum(b["count"] for b in bins), len(values))
        self.assertLessEqual(bins[0]["lo"], 0.5)
        self.assertGreaterEqual(bins[-1]["hi"], 100)
        step = bins[0]["hi"] - bins[0]["lo"]
        self.assertIn(step, (10, 20, 25, 50))
        self.assertLessEqual(len(bins), 11)

    def test_valeur_unique_et_vide(self):
        from indicators.analysis import _histogram
        self.assertEqual(_histogram([]), [])
        self.assertEqual(_histogram([2.5, 2.5]), [{"lo": 2.5, "hi": 2.5, "count": 2}])
