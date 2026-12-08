"""Remplace les données de la base par un export, en une seule transaction.

Si le chargement échoue, rien n'est modifié : la base garde ses données actuelles.
Usage : python manage.py shell < scripts/charger_donnees.py
(les chemins viennent des variables DONNEES_JSON et RELANCES_JSON).
"""

import os

from django.core.management import call_command
from django.db import transaction

import json
import tempfile


def _relances_compatibles(chemin, anciennes_references):
    """Rattache les relances aux nouvelles données.

    Un client est retrouvé par sa référence, jamais par son numéro interne : celui-ci
    peut désigner un autre client dans les données chargées. Les liens vers des
    comptes ou des clients absents sont retirés.
    """
    from django.contrib.auth import get_user_model
    from inventory.models import Customer

    comptes = set(get_user_model().objects.values_list("username", flat=True))
    par_reference = dict(Customer.objects.values_list("reference", "pk"))

    def nouveau(pk):
        return par_reference.get(anciennes_references.get(pk))

    gardes = []
    for objet in json.load(open(chemin, encoding="utf-8")):
        champs = objet["fields"]
        if objet["model"] == "inventory.remindercampaign":
            auteur = champs.get("created_by")
            if auteur and auteur[0] not in comptes:
                champs["created_by"] = None
            champs["customers"] = [nouveau(pk) for pk in champs.get("customers", []) if nouveau(pk)]
        elif objet["model"] == "inventory.remindermessage":
            champs["customer"] = nouveau(champs.get("customer"))
            if champs["customer"] is None:
                continue
        gardes.append(objet)
    sortie = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8")
    json.dump(gardes, sortie)
    sortie.close()
    return sortie.name


donnees = os.environ.get("DONNEES_JSON", "/tmp/data.json")
relances = os.environ.get("RELANCES_JSON", "")

from inventory.models import Customer as _Customer

anciennes_references = dict(_Customer.objects.values_list("pk", "reference"))

with transaction.atomic():
    call_command("flush", interactive=False, verbosity=0)
    call_command("loaddata", donnees)
    if relances and os.path.exists(relances) and os.path.getsize(relances) > 2:
        try:
            with transaction.atomic():
                call_command("loaddata", _relances_compatibles(relances, anciennes_references))
            print("Relances de recouvrement conservées.")
        except Exception as exc:  # ne doit pas annuler le chargement principal
            print(f"ATTENTION : relances non reprises ({exc}). Elles seront à recréer.")

from django.contrib.auth import get_user_model
from inventory.models import Customer, Product, Sale

derniere = Sale.objects.order_by("-sale_date").first()
print(
    f"BILAN : {Product.objects.count()} produits | {Customer.objects.count()} clients | "
    f"{Sale.objects.count()} ventes et devis | {get_user_model().objects.count()} comptes"
)
if derniere:
    print(f"Dernier document : {derniere.reference} du {derniere.sale_date:%d/%m/%Y %H:%M}")
