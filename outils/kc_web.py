"""Le pont entre la page des MP et KipeeCraft, dans le navigateur.

Ce module tourne dans Pyodide, a l'interieur du Web Worker de `kc/travail.js`.
Il ne fait que traduire : la page envoie du JSON, on appelle le coeur de
kipeecraft-py tel quel, on rend du JSON. Aucun calcul n'est refait ici --
c'est tout l'interet de Pyodide : un seul code, celui qui reproduit
KipeeCraft 1.2a au centieme pres.

Range dans `kipeecraft.zip` par `outils/page-kc.py`.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import math
import time
from pathlib import Path

from kipeecraft.core import audit as _audit
from kipeecraft.core import avant_poste
from kipeecraft.core.craft import Ingredient, Recipe, compute_precraft, precraft_boost, craft as _craft
from kipeecraft.core.craft import JEWEL_GROUPS
from kipeecraft.core.enums import Color, Ecosystem, Grade, Origin, Part, Stat, Tier
from kipeecraft.core.evolver import (TOLERANCE, Evolver, EvolverError, Memo, Score, Settings,
                                     build_pools, deficit, evaluate, part_choices,
                                     tolerance_for)
from kipeecraft.core.evolver import _passes_filter as passes_filter
from kipeecraft.core.wizard import (MODIFIERS, Choices, Level, Sources, Wish, Wizard, WizardError,
                                    target_bounds, target_range)
from kipeecraft.core.jeweler import (Jeweler, JewelerError, JewelerSettings,
                                     shopping_list)
from kipeecraft.core.materials import MaterialDatabase, type_label
from kipeecraft.core.patterns import PlanBook
from kipeecraft.core.postcraft import (RITE_BONUS, PostcraftError, PostcraftLibrary,
                                       filename_for, load_file)
from kipeecraft.formats import project as proj
from kipeecraft.formats import recipe as kc
from kipeecraft.formats.project import JEWEL_STATS

#: Ou le zip est deballe, dans le systeme de fichiers de Pyodide.
DONNEES = Path("/kc/kipeecraft/resources/defaults")
#: Les formules retouchees par le joueur, ecrites a part des d'origine.
RETOUCHES = Path("/kc/retouches")

database: MaterialDatabase | None = None
plans: PlanBook | None = None
postcraft: PostcraftLibrary | None = None
#: Demande d'arret de la recherche en cours, posee par un autre message.
arret = False


def _cle(part: Part, materiau) -> str:
    return part.value + "|" + materiau.legacy_key


def _materiau(part: Part, cle: str):
    m = database.by_legacy_key(part, cle)
    if m is None:
        raise ValueError(f"matériau inconnu : {cle}")
    return m


def demarrer(retouches_json: str) -> str:
    """Charge les donnees et rend tout ce que la page doit connaitre."""
    global database, plans, postcraft
    database = MaterialDatabase.load(DONNEES / "DB" / "Ryzom.json")
    plans = PlanBook.load()
    postcraft = PostcraftLibrary.load(DONNEES / "postcraft")
    for nom, texte in json.loads(retouches_json or "{}").items():
        try:
            _appliquer(nom, texte)
        except (PostcraftError, OSError):
            pass                 # une retouche illisible n'empeche pas le reste

    return json.dumps({
        "stats": {s.value: [s.label, s.short_label] for s in Stat},
        "pieces": {p.value: {"nom": p.label, "stats": [s.value for s in p.stats]}
                   for p in Part},
        "paliers": [[t.name, t.label] for t in Tier],
        "grades": {g.value: [g.label, g.short_label, g.legacy_name] for g in Grade},
        "ecos": {e.value: [e.label, e.legacy_name] for e in Ecosystem},
        "couleurs": {c.value: [c.label, c.name.lower()] for c in Color},
        "bijou": [s.value for s in JEWEL_STATS],
        "plans": [{
            "id": p.id, "nom": p.name, "palier": p.tier.name,
            "intitule": p.label, "complet": p.full_label,
            "categorie": p.category.label,
            "options": list(postcraft.options_of(p.id)) or [0],
            "pieces": [[pp.part.value, pp.quantity] for pp in p.parts],
            "stats": [s.value for s in p.stats],
            # Les valeurs exactes qu'on peut viser pour ses modificateurs :
            # {stat: [min, max]}, communes a toutes ses variantes.
            "cibles": _cibles(p),
        } for p in plans],
        "materiaux": {part.value: [{
            "k": m.legacy_key, "n": m.name, "t": m.type, "tl": type_label(m.type),
            "g": m.grade.value, "e": m.ecosystem.value, "c": m.color.value,
            "o": m.origin.value, "q0": m.min_quality, "q1": m.max_quality,
            "v": list(m.values), "i": m.ignored,
        } for m in database[part]] for part in Part},
        "resume": (f"{len(database)} matériaux · {len(plans)} plans · "
                   f"{len(postcraft)} jeux de formules"),
    }, ensure_ascii=False)


def _variantes(plan):
    """Les formules de postcraft de chaque variante du plan."""
    return [postcraft.get(plan.id, o) for o in (postcraft.options_of(plan.id) or (0,))]


def _cibles(plan) -> dict:
    cibles = {}
    for stat in plan.stats:
        if stat in MODIFIERS:
            plage = target_range(_variantes(plan), stat)
            if plage:
                cibles[stat.value] = list(plage)
    return cibles


def _souhait(plan, w: dict) -> Wish:
    """Un souhait de la page : un niveau (MAXIMUM...) ou une valeur exacte ("=1")."""
    stat = Stat(int(w["stat"]))
    niveau = str(w.get("niveau", "MAXIMUM"))
    if not niveau.startswith("="):
        return Wish(stat, Level[niveau])
    cible = int(niveau[1:])
    plage = target_bounds(_variantes(plan), stat, cible)
    if plage is None:
        raise WizardError(f"{stat.label} = {cible:+d} est impossible pour {plan.full_label}")
    return Wish(stat, target=cible, bounds=plage)


# ------------------------------------------------------------------ recettes

def _recette(d: dict) -> Recipe:
    """Une recette depuis la page : le plan, et par piece [[cle, nombre], ...]."""
    plan = plans[int(d["plan"])]
    recette = Recipe(plan=plan, option=int(d.get("option", 0)),
                     comment=d.get("commentaire", ""), bonus=_bonus(plan, d))
    for rang, pieces in enumerate(d["cases"]):
        part = plan.parts[rang].part
        recette.slots[rang] = [Ingredient(_materiau(part, cle), int(n))
                               for cle, n in pieces]
    return recette


def _bonus(plan, d: dict) -> str:
    """La MP d'OP demandee (d["bonus"], une fiche du jeu), seulement si le plan
    l'accepte (ampli : Maga ou Cheng ; arme : Tekorn ou Vedice) ; sinon ""."""
    fiche = d.get("bonus") or ""
    return fiche if fiche in {f for f, _, _ in avant_poste.variantes(plan)} else ""


def _vers_page(recette: Recipe) -> dict:
    return {"plan": recette.plan.id, "option": recette.option,
            "commentaire": recette.comment, "bonus": recette.bonus,
            "cases": [[[i.material.legacy_key, i.quantity] for i in case]
                      for case in recette.slots]}


def _nombres(valeurs: dict) -> dict:
    # JSON ne connait ni l'infini ni NaN : une formule qui divise par zero
    # ne doit pas casser tout l'envoi.
    return {s.value: (v if math.isfinite(v) else None) for s, v in valeurs.items()}


def calculer(demande: str) -> str:
    d = json.loads(demande)
    recette = _recette(d)
    formules = postcraft.get(recette.plan.id, recette.option)
    try:
        r = _craft(recette, formules, quality=int(d.get("qualite", 250)),
                   rite=bool(d.get("rite")), formula_quality=int(d.get("qformule", 0)))
    except PostcraftError as exc:
        r = _craft(recette, None, quality=int(d.get("qualite", 250)))
        d["erreur"] = str(exc)
    return json.dumps({
        "moyennes": _nombres(r.averages), "precraft": _nombres(r.precraft),
        "postcraft": _nombres(r.postcraft), "moyenne": r.average,
        "qualite": r.quality, "grade": r.grade.value if r.grade else None,
        "couleur": r.color.value if r.color else None, "cout": r.cost,
        "boost": r.boost, "perdu": r.wasted,
        "complete": recette.is_complete, "vide": recette.is_empty,
        "formules": formules is not None, "erreur": d.get("erreur"),
        # Bijou : ce que le jeu met a zero (pas parmi les 3 meilleures)
        "perdues": sorted(s.value for s in r.dropped),
    })


def lire_kc(texte: str) -> str:
    try:
        return json.dumps({"recette": _vers_page(kc.loads(texte, database, plans))},
                          ensure_ascii=False)
    except kc.RecipeError as exc:
        return json.dumps({"erreur": str(exc)}, ensure_ascii=False)


def ecrire_kc(demande: str) -> str:
    return kc.dumps(_recette(json.loads(demande)))


# ------------------------------------------------------------------ armure complete
#
# Une armure complete, ce sont deux plans du jeu aux memes pieces (coque ou
# tissu, doublure, rembourrage, attache) : les grandes pieces (veste,
# pantalon, et le casque en lourde) et les petites (bottes, gants, manches),
# qui en demandent moins. Le joueur compose les grandes ; les petites en
# reprennent les memes MP, dans les memes proportions.


def _repartir(quantites: list[int], total: int) -> list[int]:
    """Ramene des quantites a `total` en gardant leurs proportions.

    Plus forts restes : chacun recoit la partie entiere de sa part, puis les
    unites qui restent vont aux plus grosses parties decimales.
    """
    somme = sum(quantites)
    if not somme:
        return [0] * len(quantites)
    parts = [q * total / somme for q in quantites]
    sortie = [math.floor(x) for x in parts]
    ordre = sorted(range(len(parts)), key=lambda i: (sortie[i] - parts[i], -quantites[i]))
    for i in ordre[:total - sum(sortie)]:
        sortie[i] += 1
    return sortie


def _petite(grande: Recipe, plan) -> Recipe:
    """Les petites pieces, composees comme les grandes."""
    recette = Recipe(plan=plan, option=0, comment=grande.comment)
    for rang, case in enumerate(grande.slots):
        voulu = plan.parts[rang].quantity
        posees = sum(i.quantity for i in case)
        n = _repartir([i.quantity for i in case], voulu if posees else 0)
        recette.slots[rang] = [Ingredient(i.material, q) for i, q in zip(case, n) if q]
    return recette


def _pieces_ensemble(grande: Recipe, petite: Recipe, qualite=250, rite=False,
                     qformule=0, d: dict | None = None) -> list:
    """Chaque plan avec son precraft, et le postcraft de chacune de ses pieces
    (en % de la meilleure valeur aussi, quand la page est dans cette echelle)."""
    sortie = []
    for recette in (grande, petite):
        options = list(postcraft.options_of(recette.plan.id)) or [0]
        resultats = []
        for option in options:
            recette.option = option
            try:
                r = _craft(recette, postcraft.get(recette.plan.id, option),
                           quality=qualite, rite=rite, formula_quality=qformule)
            except PostcraftError:
                r = _craft(recette, None, quality=qualite)
            resultats.append((option, r))
        recette.option = options[0]
        r = resultats[0][1]
        sortie.append({
            "plan": recette.plan.id, "recette": _vers_page(recette),
            "precraft": _nombres(r.precraft), "moyenne": r.average,
            "qualite": r.quality, "grade": r.grade.value if r.grade else None,
            "couleur": r.color.value if r.color else None, "cout": r.cost,
            "complete": recette.is_complete, "vide": recette.is_empty,
            "pieces": [{"option": o, "postcraft": _nombres(x.postcraft),
                        "pourcent": _nombres(_pourcents(recette.plan, x.precraft, dict(d, option=o)))
                        if d and d.get("echelle") == "pct" else {}}
                       for o, x in resultats],
        })
    return sortie


def ensemble(demande: str) -> str:
    """Le simulateur d'une armure complete : la recette des grandes pieces,
    et `petit`, le plan des petites."""
    d = json.loads(demande)
    grande = _recette(d)
    # 29/11 : les petites pieces deja composees par la page
    # (d["petite"], cases au format de la page) passent avant celles
    # deduites des grandes, sinon le simulateur ne montre plus sa recette.
    cases = d.get("petite")
    if cases:
        petite = _recette({"plan": int(d["petit"]), "cases": cases,
                           "commentaire": grande.comment})
    else:
        petite = _petite(grande, plans[int(d["petit"])])
    return json.dumps({"plans": _pieces_ensemble(
        grande, petite, int(d.get("qualite", 250)), bool(d.get("rite")),
        int(d.get("qformule", 0)))}, ensure_ascii=False)


# ------------------------------------------------------------------ formules

def _appliquer(nom: str, texte: str) -> None:
    RETOUCHES.mkdir(parents=True, exist_ok=True)
    chemin = RETOUCHES / nom
    chemin.write_text(texte, encoding="cp1252", errors="replace")
    f = load_file(chemin)
    postcraft.entries[(f.pattern_id, f.option)] = f


def formules(plan_id: int, option: int) -> str:
    plan = plans[plan_id]
    f = postcraft.get(plan_id, option)
    origine = load_file(DONNEES / "postcraft" / f.path.name) if f and f.path else None
    return json.dumps({
        "fichier": f.path.name if f and f.path else
                   filename_for(plan_id, option, plan.name),
        "texte": f.to_text() if f else "",
        "origine": origine.to_text() if origine else "",
        "problemes": list(f.problems) if f else [],
    }, ensure_ascii=False)


def retoucher(nom: str, texte: str) -> str:
    """Applique une retouche ; rend les anomalies de lecture."""
    try:
        _appliquer(nom, texte)
    except PostcraftError as exc:
        return json.dumps({"erreur": str(exc)}, ensure_ascii=False)
    f = load_file(RETOUCHES / nom)
    return json.dumps({"problemes": list(f.problems)}, ensure_ascii=False)


def retablir(nom: str) -> str:
    f = load_file(DONNEES / "postcraft" / nom)
    postcraft.entries[(f.pattern_id, f.option)] = f
    return "{}"


# ------------------------------------------------------------------ audit

def auditer() -> str:
    rapport = _audit.audit(database, plans, postcraft)
    return json.dumps({
        "resume": rapport.summary(),
        "examine": rapport.checked,
        "constats": [[f.severity.value, f.severity.label, f.category, f.subject,
                      f.message] for f in rapport],
    }, ensure_ascii=False)


# ------------------------------------------------------------------ bijouterie

def _projet(d: dict) -> proj.JewelerProject:
    return proj.build_jeweler(int(d["plan"]), _conditions(d), _filtres(d), _maitre(d),
                              min_quality=int(d.get("qmin", 0)) or -1,
                              use_ignored=bool(d.get("ecartes")),
                              jewel_races=tuple(d.get("races", ())))


def projet_vers_page(texte: str) -> str:
    """Un `.kcj` relu, dans la forme du formulaire de la page."""
    try:
        p = proj.loads(texte)
    except proj.ProjectError as exc:
        return json.dumps({"erreur": str(exc)}, ensure_ascii=False)
    if not isinstance(p, proj.JewelerProject):
        return json.dumps({"erreur": "projet Armurerie, pas Bijouterie"},
                          ensure_ascii=False)
    return json.dumps({"projet": {
        "plan": p.pattern_id,
        "conditions": _conditions_vers_page(p.conditions),
        "filtres": _filtres_vers_page(p.filters),
        "maitre": _maitre_vers_page(p.master_filter),
        "qmin": max(0, p.min_quality), "ecartes": p.use_ignored,
        "races": list(p.jewel_races),
    }}, ensure_ascii=False)


def projet_kcj(demande: str) -> str:
    return proj.dumps(_projet(json.loads(demande)))


def arreter() -> None:
    global arret
    arret = True


async def _derouler(moteur, reglages, avancer, apercu=None) -> None:
    """La boucle de `run`, commune a l'Evolver et a la Bijouterie.

    `run` est d'un seul tenant : dans un worker, elle empecherait le message
    « arreter » d'arriver. On deroule donc ses tours ici, avec un `await`
    toutes les 150 ms -- la boucle est la meme, seule la respiration change.

    `apercu(meilleur)` rend le resultat tel que la recherche le rendrait si
    elle s'arretait la (None s'il serait refuse) : la page l'affiche en cours
    de route, pour qu'on puisse arreter des que la recette suffit. Seulement
    quand la meilleure a change, et au plus deux fois par seconde : le calcul
    du postcraft n'est pas gratuit.
    """
    global arret
    arret = False
    debut = time.monotonic()
    souffle = debut
    montre = 0.0
    change = True
    oisif = 0
    population = moteur._new_population()
    moteur._record(population[0])
    while not arret:
        if reglages.stop_when_satisfied and moteur.best and moteur.best.score.is_perfect:
            break
        ecoule = time.monotonic() - debut
        if reglages.time_limit and ecoule >= reglages.time_limit:
            break
        moteur._generation += 1
        population = moteur._next_population(population)
        if moteur._record(population[0]):
            change = True
            oisif = 0
        else:
            oisif += 1
            if reglages.patience and oisif >= reglages.patience:
                oisif = 0
                moteur._restarts += 1
                population = moteur._new_population()
        if time.monotonic() - souffle >= 0.15:
            souffle = time.monotonic()
            meilleur = moteur.best
            # cle : pour que la page compare les recherches paralleles
            avance = {"generation": moteur.generation, "ecoule": ecoule,
                      "etat": meilleur.score.describe() if meilleur else "…",
                      "cle": list(meilleur.score.key) if meilleur else None}
            if apercu and meilleur and change and souffle - montre >= 0.5:
                montre = souffle
                change = False
                try:
                    rendu = apercu(meilleur)
                except Exception:
                    # Un apercu rate ne doit pas couler la recherche
                    rendu = {"erreur": "apercu"}
                avance["apercu"] = None if rendu.get("erreur") else rendu
            avancer(json.dumps(avance, ensure_ascii=False))
            await asyncio.sleep(0)


def _filtrer(pools, plan, ecartes_, permis, employer_ecartes):
    """Ce que la page ajoute aux filtres : les materiaux ecartes par le
    joueur, et le stock du hall quand on ne veut que lui."""
    ecartes = {tuple(x.split("|", 1)) for x in ecartes_}
    pieces = [pp.part for pp in plan.parts]
    pools = tuple(tuple(m for m in pool
                        if (employer_ecartes or (part.value, m.legacy_key) not in ecartes)
                        and (permis is None or m.legacy_key in permis))
                  for pool, part in zip(pools, pieces))
    vides = [p.label for p, pool in zip(pieces, pools) if not pool]
    if vides:
        raise EvolverError("aucun matériau ne passe les filtres pour " + ", ".join(vides))
    return pools


# ------------------------------------------------------------------ stock du hall
#
# "Seulement le stock du hall" : la page envoie, MP par MP, ce que le hall en
# a. Une recette qui en demande plus est penalisee de mille points par unite
# en trop : elle passe derriere toutes celles qui tiennent dans le stock. Si
# la meilleure trouvee deborde encore, c'est que le hall ne suffit pas.

TROP = 1000.0


def _stock(d: dict):
    """Le stock du hall envoye par la page, ou None hors de ce mode."""
    permis = d.get("permis")
    return {k: int(n) for k, n in permis.items()} if isinstance(permis, dict) else None


def _unites(genes, pools, compte: dict, fois: int = 1) -> None:
    """Ajoute a `compte` les unites de chaque MP d'un genome (rangs tries)."""
    for pool, gene in zip(pools, genes):
        for rang in gene:
            cle = pool[rang].legacy_key
            compte[cle] = compte.get(cle, 0) + fois


def _exces(compte: dict, stock: dict) -> int:
    return sum(max(0, n - stock.get(k, 0)) for k, n in compte.items())


def _exces_recettes(recettes, stock: dict) -> int:
    """Unites demandees au-dela du stock, pour des (recette, nombre de pieces)."""
    compte: dict = {}
    for recette, fois in recettes:
        for case in recette.slots:
            for i in case:
                cle = i.material.legacy_key
                compte[cle] = compte.get(cle, 0) + i.quantity * fois
    return _exces(compte, stock)


def _brider(moteur, stock: dict, unites) -> None:
    """Penalise, dans `moteur`, ce qui depasse le stock. `unites(x)` rend les
    unites de chaque MP de l'individu x."""
    _penaliser(moteur, lambda x: _exces(unites(x), stock))


def _penaliser(moteur, exces) -> None:
    """Penalise, dans `moteur`, de TROP points chaque unite que `exces(x)`
    compte en faute ; _measure rend un Score ou un couple (precraft, Score)
    selon le moteur."""
    mesure = moteur._measure
    # Memoire bornee, comme celle du moteur : sans borne, une recherche sans
    # fin de duree remplissait la memoire du navigateur
    connus = Memo()

    def _measure(x):
        r = connus.get(x)
        if r is not None:
            return r
        r = mesure(x)
        trop = exces(x)
        if trop:
            score = r[1] if isinstance(r, tuple) else r
            score = dataclasses.replace(score, penalty=score.penalty + TROP * trop, satisfied=0)
            r = (r[0], score) if isinstance(r, tuple) else score
        connus[x] = r
        return r

    moteur._measure = _measure


# ------------------------------------------------------------------ un seul pays
#
# Le jeu refuse une armure, une arme ou un bijou qui melange les MP de deux pays :
# Desert et Jungle ensemble, c'est impossible. Une recette, c'est donc un pays
# et des Primes Racines, rien d'autre : ni MP sans region (basiques, fines) ni
# corrompues. Un pays seul, sans Primes Racines, reste permis. La race choisie
# fixe le pays : Matis = Foret. Exception, le Maraudeur (skin 3, multi-race) :
# tout est permis, tous les pays ensemble et toutes les MP.
# TODO a verifier en jeu : les MP corrompues, permises seulement en Maraudeur.

PAYS = {Ecosystem.FOREST, Ecosystem.LAKE, Ecosystem.DESERT, Ecosystem.JUNGLE}
#: Race demandee par la page (1 a 4) -> son pays.
RACES = {1: Ecosystem.DESERT, 2: Ecosystem.FOREST, 3: Ecosystem.LAKE, 4: Ecosystem.JUNGLE}
MARAUDEUR = 5


def _du_pays(pools, plan, pays=None):
    """Les pools reduits aux Primes Racines et a `pays` (a tous les pays si
    None : la penalite _hors_pays en garde ensuite un seul)."""
    permis = {Ecosystem.PRIME_ROOTS} | ({pays} if pays else PAYS)
    pieces = [pp.part for pp in plan.parts]
    pools = tuple(tuple(m for m in pool if m.ecosystem in permis) for pool in pools)
    vides = [p.label for p, pool in zip(pieces, pools) if not pool]
    if vides:
        quoi = pays.label if pays else "d'un pays"
        raise EvolverError(f"aucun matériau {quoi} ou Primes Racines pour " + ", ".join(vides))
    return pools


def _hors_pays(genome, pools) -> int:
    """Unites d'un genome qui ne sont pas du pays le plus employe."""
    compte: dict = {}
    for pool, gene in zip(pools, genome):
        for rang in gene:
            e = pool[rang].ecosystem
            if e in PAYS:
                compte[e] = compte.get(e, 0) + 1
    return sum(compte.values()) - max(compte.values(), default=0)


def _pays_recette(recette) -> set:
    return {i.material.ecosystem for case in recette.slots for i in case
            if i.material.ecosystem in PAYS}


def _hall_insuffisant(trop: int) -> str:
    return json.dumps({"erreur": f"Le hall n'a pas assez de MP pour ces conditions : la meilleure "
                       f"recette trouvée en demande {trop} de plus que son stock. Assouplis les "
                       "conditions, baisse Q min, ou décoche « Seulement le stock du hall »."},
                      ensure_ascii=False)


def _signature(lieu: str, d: dict) -> str:
    """Le commentaire d'une recette trouvee : qui l'a cherchee, et avec quoi.
    Le nom vient de la page, celui du joueur connecte."""
    auteur = str(d.get("auteur") or "").strip()
    return f"Créée par {auteur} avec {lieu}" if auteur else f"Créée par {lieu}"


def _nb_pieces(plan) -> int:
    """Pieces d'une armure complete faites avec ce plan : une par variante."""
    return len(list(postcraft.options_of(plan.id)) or [0])


def _a_faire(d: dict, plan, petit) -> tuple:
    """Pieces a fabriquer (grandes, petites) que le stock doit couvrir : celles
    que la page demande (une armure deja en partie faite), sinon toutes en
    armure complete et une seule pour un plan seul."""
    def borne(cle, p, defaut):
        v = d.get(cle)
        return min(max(int(v), 1), _nb_pieces(p)) if v else defaut
    if petit:
        return borne("nb", plan, _nb_pieces(plan)), borne("nb_petit", petit, _nb_pieces(petit))
    return borne("nb", plan, 1), 1


def _conditions(d: dict):
    return tuple(proj.Condition(
        stat=Stat(c["stat"]) if c.get("stat") else None,
        weight=int(c.get("priorite", 1)) if c.get("stat") else 0,
        operator=proj.Operator(int(c.get("op", 0))),
        value=float(c.get("valeur", 0))) for c in d.get("conditions", ()))


def _filtres(d: dict):
    return tuple(proj.MaterialFilter(**{k: int(f.get(k, 0)) for k in
                 ("grade", "ecosystem", "name", "type", "color", "origin")})
                 for f in d.get("filtres", ()))


def _maitre(d: dict):
    maitre = d.get("maitre", {})
    return proj.MasterFilter(
        harvested_grades=frozenset(maitre.get("fores", ())),
        looted_grades=frozenset(maitre.get("lootes", ())),
        ecosystems=frozenset(maitre.get("ecos", ())))


def _maitre_vers_page(m) -> dict:
    return {"fores": sorted(m.harvested_grades), "lootes": sorted(m.looted_grades),
            "ecos": sorted(m.ecosystems)}


def _filtres_vers_page(filtres) -> list:
    return [{k: getattr(f, k) for k in
             ("grade", "ecosystem", "name", "type", "color", "origin")} for f in filtres]


def _conditions_vers_page(conditions) -> list:
    return [{"stat": c.stat.value if c.stat else 0, "priorite": c.weight,
             "op": int(c.operator), "valeur": c.value} for c in conditions]


# ------------------------------------------------------------------ valeurs du jeu
#
# Le joueur pense en postcraft (« un ampli a 97 % ») ; l'Evolver cherche sur
# les pourcentages de precraft (0 a 100). Trois echelles pour les conditions :
#   - "precraft" : celle de l'original ;
#   - "pct" : le postcraft en % de la meilleure valeur que l'objet peut avoir
#     en jeu (celle d'un precraft de 100). Ampli : magie de 20 a 100, donc
#     97 % = 97 ; durabilite max 300 : 95 % = 285 ; poids : 100 % = le plus
#     leger possible. Monte toujours avec le precraft. Les modificateurs
#     d'esquive et de parade (+1, -2... souvent negatifs) restent en valeur
#     du jeu : un pourcentage n'y a pas de sens ;
#   - "jeu" : la valeur du jeu brute (formulaires enregistres le 09/11).
# Les formules de postcraft du plan font le lien : valeur du jeu =
# formule(precraft, Q des formules, rite). Elles sont monotones ; on les
# inverse par dichotomie. Une formule decroissante (le poids) retourne le
# sens de la comparaison en valeur brute.

class EchelleError(ValueError):
    """Une condition hors precraft qui ne se convertit pas."""


MODIFICATEURS = {Stat(7), Stat(8), Stat(9), Stat(10)}


def _fonction_jeu(plan, stat: Stat, d: dict):
    """precraft -> valeur du jeu pour cette caracteristique, ou None si le
    plan n'a pas de formule pour elle."""
    formules = postcraft.get(plan.id, int(d.get("option", 0)))
    f = formules.formulas.get(stat) if formules is not None else None
    if f is None:
        return None
    q = float(d.get("qformule", 250))
    r = RITE_BONUS if d.get("rite") else 0.0
    return lambda p: float(f(precraft=float(p), quality=q, rite=r))


def _vers_precraft(g, valeur: float) -> float:
    """Le precraft qui donne `valeur` en jeu. Hors de [g(0), g(100)], la droite
    est prolongee : la condition reste impossible (ou toujours tenue), et son
    ecart garde un sens."""
    a, b = g(0.0), g(100.0)
    pente = (b - a) / 100.0
    if (b - valeur) * pente < 0:
        return 100.0 + (valeur - b) / pente
    if (valeur - a) * pente < 0:
        return (valeur - a) / pente
    bas, haut = 0.0, 100.0
    for _ in range(60):
        milieu = (bas + haut) / 2
        if (g(milieu) - valeur) * pente < 0:
            bas = milieu
        else:
            haut = milieu
    return (bas + haut) / 2


def _en_pct(stat: Stat, echelle: str) -> bool:
    return echelle == "pct" and stat not in MODIFICATEURS


def _croissant(g, stat: Stat, echelle: str) -> bool:
    """La valeur dans cette echelle monte-t-elle avec le precraft ?"""
    return echelle == "precraft" or _en_pct(stat, echelle) or g(100.0) > g(0.0)


def _depuis_precraft(g, stat: Stat, p: float, echelle: str) -> float:
    if echelle == "precraft":
        return p
    v = g(p)
    if not _en_pct(stat, echelle):
        return v
    meilleure = g(100.0)
    if g(100.0) > g(0.0):
        return 100.0 * v / meilleure
    return 100.0 * meilleure / v if v > 0 else 0.0


def _vers_precraft_de(g, stat: Stat, x: float, echelle: str) -> float:
    if echelle == "precraft":
        return x
    if _en_pct(stat, echelle):
        meilleure = g(100.0)
        if g(100.0) > g(0.0):
            x = x * meilleure / 100.0
        else:
            # poids : 100 % = le plus leger ; 0 % ou moins, aucun poids ne convient
            x = 100.0 * meilleure / x if x > 0 else 1e9
    return _vers_precraft(g, x)


def _utilisable(g, stat: Stat, echelle: str) -> bool:
    """Une formule qui depend des MP, et un % qui a un sens (meilleure > 0)."""
    if g is None or abs(g(100.0) - g(0.0)) < 1e-9:
        return False
    return not _en_pct(stat, echelle) or min(g(0.0), g(100.0)) >= 0 and max(g(0.0), g(100.0)) > 0


_INVERSE = {proj.Operator.GREATER: proj.Operator.LESS, proj.Operator.LESS: proj.Operator.GREATER,
            proj.Operator.EQUAL: proj.Operator.EQUAL}


def _convertir(conditions, plan, d: dict, de: str, vers: str, marge: bool = False):
    """Les conditions passees de l'echelle `de` a l'echelle `vers`.

    `marge` (vers le precraft, pour chercher) ajoute la tolerance de l'Evolver
    du bon cote : une condition dite tenue l'est alors aussi en jeu, sans
    qu'un 97 tenu a 0,01 pres s'affiche 96,99. Rend (conditions, stats qui ne
    se convertissent pas, laissees telles quelles)."""
    sortie, figees = [], []
    for c in conditions:
        if not c.is_set or de == vers:
            sortie.append(c)
            continue
        g = _fonction_jeu(plan, c.stat, d)
        if not all(_utilisable(g, c.stat, e) for e in (de, vers) if e != "precraft"):
            figees.append(c.stat.label)
            sortie.append(c)
            continue
        p = _vers_precraft_de(g, c.stat, c.value, de)
        op = c.operator if _croissant(g, c.stat, de) else _INVERSE[c.operator]
        if vers == "precraft":
            # Sans passer la borne : "100 %" demandait 100,01 de precraft, et
            # la recette parfaite etait annoncee non tenue
            if marge and op is proj.Operator.GREATER and p <= 100:
                p = min(100.0, p + TOLERANCE)
            elif marge and op is proj.Operator.LESS and p >= 0:
                p = max(0.0, p - TOLERANCE)
            valeur = round(p, 6 if marge else 4)
        else:
            valeur = round(_depuis_precraft(g, c.stat, p, vers), 4)
            op = op if _croissant(g, c.stat, vers) else _INVERSE[op]
        sortie.append(dataclasses.replace(c, operator=op, value=valeur))
    return tuple(sortie), figees


def _plein(conditions):
    """"= 100 %" veut dire le maximum. Une egalite tolere un demi-point de
    precraft : 99,83 % passait pour 100 %. Au maximum, on cherche donc ">"."""
    return tuple(dataclasses.replace(c, operator=proj.Operator.GREATER, value=100.0)
                 if c.is_set and c.operator is proj.Operator.EQUAL and abs(c.value - 100.0) < 1e-3
                 else c for c in conditions)


def _en_precraft(d: dict, plan, marge: bool = False):
    """Les conditions de la page, en precraft. Erreur si l'une ne se convertit
    pas (sa valeur en jeu ne depend pas des MP pour cet objet)."""
    conditions = _conditions(d)
    de = d.get("echelle") or "precraft"
    if de == "precraft":
        return _plein(conditions) if marge else conditions
    conditions, figees = _convertir(conditions, plan, d, de, "precraft", marge)
    if figees:
        raise EchelleError(", ".join(figees) + " : la valeur en jeu ne dépend pas des MP pour "
                           + plan.full_label + ". Retire cette condition, ou passe en précraft.")
    return _plein(conditions) if marge else conditions


def _ecart_echelle(plan, c, ecart: float, d: dict) -> float:
    """L'ecart d'une condition (precraft) dans l'echelle de la page."""
    echelle = d.get("echelle") or "precraft"
    if echelle == "precraft":
        return ecart
    g = _fonction_jeu(plan, c.stat, d)
    if not _utilisable(g, c.stat, echelle):
        return ecart
    obtenu = c.value + ecart if c.operator is proj.Operator.LESS else c.value - ecart
    return abs(_depuis_precraft(g, c.stat, c.value, echelle)
               - _depuis_precraft(g, c.stat, obtenu, echelle))


def _pourcents(plan, precraft: dict, d: dict) -> dict:
    """Le postcraft en % de la meilleure valeur, stat par stat (echelle pct)."""
    sortie = {}
    for stat, p in precraft.items():
        g = _fonction_jeu(plan, stat, d)
        if _utilisable(g, stat, "pct") and _en_pct(stat, "pct"):
            sortie[stat] = _depuis_precraft(g, stat, p, "pct")
    return sortie


def convertir(demande: str) -> str:
    """Le bouton d'echelle des conditions : memes conditions, autres valeurs.
    {plan, conditions, de, vers ("precraft" | "pct" | "jeu"), qformule, rite}"""
    d = json.loads(demande)
    plan = plans[int(d["plan"])]
    conditions, figees = _convertir(_conditions(d), plan, d, d.get("de") or "precraft",
                                    d.get("vers") or "pct")
    return json.dumps({"conditions": _conditions_vers_page(conditions), "figees": figees},
                      ensure_ascii=False)


# ------------------------------------------------------------------ evolver

def _projet_evolver(d: dict, marge: bool = False) -> proj.EvolverProject:
    """Le formulaire de la page en projet .kce : conditions en precraft, comme
    l'original, meme saisies en valeurs du jeu (EchelleError sinon)."""
    conditions = _en_precraft(d, plans[int(d["plan"])], marge)
    p = proj.build_evolver(int(d["plan"]), conditions, _filtres(d), _maitre(d),
                           min_quality=int(d.get("qmin", 0)) or -1,
                           max_quality=int(d.get("qmax", 0)) or -1,
                           forced_color=int(d.get("couleur", 0)),
                           use_ignored=bool(d.get("ecartes")))
    # build_evolver ne l'ecrit pas ; la cle est celle de l'original.
    p.raw["CB_force_boost"] = str(int(bool(d.get("boost"))))
    filtres = d.get("filtres", ())
    if any(int(f.get("nb") or 0) for f in filtres):
        p.raw[CLE_LIGNES] = json.dumps(
            [{"nb": int(f.get("nb") or 0), "plus": _filtres_vers_page(map(_filtre, f.get("plus") or ()))}
             for f in filtres], separators=(",", ":"))
    return p


def projet_kce(demande: str) -> str:
    return proj.dumps(_projet_evolver(json.loads(demande)))


def kce_vers_page(texte: str, options: str = "{}") -> str:
    """Un .kce (conditions en precraft) pour la page ; `options` dit l'echelle
    de la page ({echelle, qformule, rite}), vers laquelle on convertit."""
    try:
        p = proj.loads(texte)
    except proj.ProjectError as exc:
        return json.dumps({"erreur": str(exc)}, ensure_ascii=False)
    if not isinstance(p, proj.EvolverProject):
        return json.dumps({"erreur": "projet Bijouterie, pas Armurerie"}, ensure_ascii=False)
    return json.dumps({"projet": _evolver_vers_page(p, json.loads(options or "{}"))},
                      ensure_ascii=False)


def _avec_lignes(p) -> list:
    """Les filtres d'un .kce, avec les MP par piece s'il en porte."""
    filtres = _filtres_vers_page(p.filters)
    try:
        for f, x in zip(filtres, json.loads(p.raw.get(CLE_LIGNES) or "[]")):
            nb = min(max(int(x.get("nb") or 0), 0), LIGNES_MAX)
            if nb:
                f["nb"] = nb
                f["plus"] = _filtres_vers_page(map(_filtre, x.get("plus") or ()))[:LIGNES_MAX - 1]
    except (ValueError, TypeError, AttributeError):
        pass                     # un .kce abime a la main : ses filtres simples restent
    return filtres


def _evolver_vers_page(p: proj.EvolverProject, options: dict | None = None) -> dict:
    """Un projet pour la page. Ses conditions sont en precraft ; si la page est
    en valeurs du jeu (options["echelle"]), elles y sont converties, sauf
    quand une condition ne s'y convertit pas : tout reste alors en precraft."""
    options = options or {}
    conditions, echelle = p.conditions, "precraft"
    voulue = options.get("echelle") or "precraft"
    if voulue != "precraft" and p.pattern_id in plans:
        converties, figees = _convertir(p.conditions, plans[p.pattern_id], options, "precraft", voulue)
        if not figees:
            conditions, echelle = converties, voulue
    return {
        "plan": p.pattern_id, "conditions": _conditions_vers_page(conditions), "echelle": echelle,
        "filtres": _avec_lignes(p), "maitre": _maitre_vers_page(p.master_filter),
        "qmin": max(0, p.min_quality), "qmax": max(0, p.max_quality),
        "couleur": p.forced_color, "ecartes": p.use_ignored, "boost": p.prefer_boost,
    }


def assistant(demande: str) -> str:
    """Les trois reponses de l'assistant, traduites en formulaire complet.

    C'est `core.wizard` qui traduit : priorites selon le rang, grade minimal
    sur les deux origines, meme filtre d'origine sur chaque piece.
    """
    d = json.loads(demande)
    try:
        choix = Choices(
            plan=plans[int(d["plan"])],
            wishes=tuple(_souhait(plans[int(d["plan"])], w)
                         for w in d.get("souhaits", ()) if w.get("stat")),
            min_grade=Grade(int(d.get("grade", 1))),
            sources=Sources[d.get("sources", "ANY")],
            prime_roots=bool(d.get("primes", True)),
            min_quality=int(d.get("qmin", 0)) or -1)
    except (WizardError, ValueError, KeyError) as exc:
        return json.dumps({"erreur": str(exc)}, ensure_ascii=False)
    return json.dumps({"projet": _evolver_vers_page(Wizard(choix).to_project(), d)},
                      ensure_ascii=False)


class EvolverEnsemble(Evolver):
    """L'Evolver d'une armure complete.

    Il compose les grandes pieces, comme d'habitude ; chaque recette essayee
    est aussi reduite aux petites pieces, et c'est la moins bonne des deux
    qui compte : une condition n'est tenue que si elle l'est partout.
    """

    def __init__(self, settings: Settings, pools, petit) -> None:
        super().__init__(settings, pools)
        self.petit = petit
        self._petites = tuple(p.quantity for p in petit.parts)

    def _une(self, genome) -> tuple:
        totals: dict = {}
        counts: dict = {}
        colors: dict = {}
        for pool, gene, part in zip(self.pools, genome, self._parts, strict=True):
            for index, quantity in gene:
                material = pool[index]
                colors[material.color] = colors.get(material.color, 0) + quantity
                for stat, value in zip(part.stats, material.values, strict=True):
                    totals[stat] = totals.get(stat, 0.0) + value * quantity
                    counts[stat] = counts.get(stat, 0) + quantity
        averages = {stat: totals[stat] / counts[stat] for stat in Stat if counts.get(stat)}
        precraft, average, offset = compute_precraft(averages)
        boost = precraft_boost(averages, offset)
        matches = True
        if self.settings.forced_color is not None and colors:
            dominant = max(colors.items(), key=lambda item: (item[1], -item[0].game_rank))[0]
            matches = dominant is self.settings.forced_color
        s = self.settings
        return precraft, evaluate(precraft, self._conditions, average, matches,
                                  s.tolerance, s.equal_tolerance, boost=boost,
                                  prefer_boost=s.prefer_boost)

    def _reduit(self, genome) -> tuple:
        sortie = []
        for gene, voulu in zip(genome, self._petites, strict=True):
            tally: dict = {}
            for value in gene:
                tally[value] = tally.get(value, 0) + 1
            cles = sorted(tally)
            n = _repartir([tally[k] for k in cles], voulu)
            sortie.append(tuple((k, q) for k, q in zip(cles, n) if q))
        return tuple(sortie)

    def _measure(self, genome):
        known = self._cache.get(genome)
        if known is not None:
            return known
        self._evaluations += 1
        grande = []
        for gene in genome:
            tally: dict = {}
            for value in gene:
                tally[value] = tally.get(value, 0) + 1
            grande.append(tuple(sorted(tally.items())))
        precraft, a = self._une(tuple(grande))
        petit, b = self._une(self._reduit(genome))
        s = self.settings
        # Tenue des deux cotes, ou pas tenue du tout
        tenues = sum(1 for c in self._conditions
                     if all(x.get(c.stat) is not None
                            and deficit(c, x[c.stat]) <= tolerance_for(c, s.tolerance, s.equal_tolerance)
                            for x in (precraft, petit)))
        outcome = (precraft, Score(
            penalty=a.penalty + b.penalty, satisfied=tenues, total=a.total,
            average=min(a.average, b.average),
            matches_color=a.matches_color and b.matches_color,
            boost=min(a.boost, b.boost), prefer_boost=a.prefer_boost))
        self._cache[genome] = outcome
        return outcome


# ------------------------------------------------------------------ MP par piece
#
# "Nombre de MP" (31/12) : pour chaque piece, le joueur peut
# fixer combien de MP differentes la composent (1 a 5), et filtrer chacune a
# part. La recette emploie alors exactement une MP par ligne de filtres, toutes
# differentes ; la recherche ne choisit que les MP et le dosage. Une ligne
# laissee vide, c'est "une autre MP que celles des lignes remplies".

LIGNES_MAX = 5
#: Cle ajoutee au .kce pour ces lignes ; l'original ne connait qu'un filtre.
CLE_LIGNES = "KCW_Lignes"


def _filtre(f: dict):
    return proj.MaterialFilter(**{k: int(f.get(k) or 0) for k in
                               ("grade", "ecosystem", "name", "type", "color", "origin")})


def _lignes_demandees(d: dict, plan) -> list:
    """Piece par piece : None (libre) ou la liste des filtres de ses MP."""
    filtres = d.get("filtres", ())
    sortie = []
    for i in range(len(plan.parts)):
        f = filtres[i] if i < len(filtres) else {}
        nb = min(max(int(f.get("nb") or 0), 0), LIGNES_MAX)
        lignes = [_filtre(x) for x in [f, *(f.get("plus") or ())][:nb]]
        lignes += [proj.MaterialFilter()] * (nb - len(lignes))
        sortie.append(lignes or None)
    return sortie


def _representants(lignes) -> list | None:
    """Une MP differente par ligne, ou None si c'est impossible (couplage)."""
    pris: dict = {}

    def placer(i, vus) -> bool:
        for cle in sorted(lignes[i]):
            if cle in vus:
                continue
            vus.add(cle)
            if cle not in pris or placer(pris[cle], vus):
                pris[cle] = i
                return True
        return False

    for i in range(len(lignes)):
        if not placer(i, set()):
            return None
    return [cle for cle, _i in sorted(pris.items(), key=lambda x: x[1])]


def _catalogues(d: dict, plan, projet, choix: int, petit=None):
    """Les MP permises, piece par piece, et les lignes de chaque piece : None
    (libre) ou, ligne par ligne, les cles des MP qui y vont."""
    demandees = _lignes_demandees(d, plan)
    filtres = [proj.MaterialFilter() if x else f for f, x in zip(projet.filters, demandees)]
    pools = build_pools(plan, database, filters=filtres, master=projet.master_filter,
                        use_ignored=projet.use_ignored, min_quality=projet.min_quality,
                        max_quality=projet.max_quality)
    pools = _filtrer(pools, plan, d.get("liste_ecartes", ()),
                     set(d["permis"]) if d.get("permis") is not None else None,
                     projet.use_ignored)
    race = RACES.get(choix)
    if choix != MARAUDEUR:
        pools = _du_pays(pools, plan, race)
    if not any(demandees):
        return pools, None

    lignes, reduits = [], []
    for i, (pp, pool, voulues) in enumerate(zip(plan.parts, pools, demandees)):
        if not voulues:
            lignes.append(None)
            reduits.append(pool)
            continue
        nom = pp.part.label
        unites = min(pp.quantity, petit.parts[i].quantity) if petit else pp.quantity
        if len(voulues) > unites:
            raise EvolverError(f"{nom} : {len(voulues)} MP demandées pour {unites} unités"
                               + (" (petites pièces)" if petit else ""))
        noms, types = part_choices(database, pp.part)
        remplies = [f for f in voulues if not f.is_empty]
        cles = []
        for n, f in enumerate(voulues, 1):
            if f.is_empty:
                ligne = frozenset(m.legacy_key for m in pool
                                  if not any(passes_filter(m, g, noms, types) for g in remplies))
            else:
                ligne = frozenset(m.legacy_key for m in pool if passes_filter(m, f, noms, types))
            if not ligne:
                raise EvolverError(f"{nom}, MP n° {n} : aucun matériau ne passe les filtres")
            cles.append(ligne)
        if _representants(cles) is None:
            raise EvolverError(f"{nom} : pas assez de MP différentes pour en mettre {len(voulues)}")
        lignes.append(tuple(cles))
        union = frozenset().union(*cles)
        reduits.append(tuple(m for m in pool if m.legacy_key in union))

    if choix != MARAUDEUR and race is None:
        # Un seul pays par recette : ne garder que ceux qui remplissent tout
        possibles = set()
        for pays in PAYS:
            permises = [{m.legacy_key for m in pool if m.ecosystem in (pays, Ecosystem.PRIME_ROOTS)}
                        for pool in reduits]
            if all(p and (x is None or _representants([y & p for y in x]) is not None)
                   for p, x in zip(permises, lignes)):
                possibles.add(pays)
        if not possibles:
            raise EvolverError("ces MP ne vont pas ensemble : aucun pays (avec les Primes Racines) "
                               "ne fournit toutes celles demandées, et le jeu refuse de mélanger "
                               "deux pays")
        possibles.add(Ecosystem.PRIME_ROOTS)
        reduits = [tuple(m for m in pool if m.ecosystem in possibles) for pool in reduits]
        gardees = [{m.legacy_key for m in pool} for pool in reduits]
        lignes = [x and tuple(y & g for y in x) for x, g in zip(lignes, gardees)]
    return tuple(reduits), tuple(lignes)


class _ParLignes:
    """L'Evolver quand le nombre de MP d'une piece est fixe : chaque piece
    reglee garde, a tout moment, une MP differente par ligne de filtres."""

    def poser_lignes(self, lignes) -> None:
        self._lignes = []
        self._secours = []
        for pool, x in zip(self.pools, lignes):
            if x is None:
                self._lignes.append(None)
                self._secours.append(None)
                continue
            rangs = {m.legacy_key: i for i, m in enumerate(pool)}
            self._lignes.append(tuple(tuple(sorted(rangs[c] for c in y)) for y in x))
            self._secours.append([rangs[c] for c in _representants(x)])
        self._dans = [x and tuple(frozenset(y) for y in x) for x in self._lignes]

    def _random_gene(self, index: int):
        lignes = self._lignes[index]
        if lignes is None:
            return super()._random_gene(index)
        rng = self._random
        choix = None
        for _ in range(10):
            essai = [rng.choice(x) for x in lignes]
            if len(set(essai)) == len(essai):
                choix = essai
                break
        choix = choix or self._secours[index]
        reste = self.quantities[index] - len(choix)
        return tuple(sorted(choix + [rng.choice(choix) for _ in range(reste)]))

    def _associer(self, rangs, index: int) -> list:
        """Les MP d'une piece, rangees dans l'ordre des lignes."""
        dans = self._dans[index]

        def suite(i, libres):
            if i == len(dans):
                return []
            for r in libres:
                if r in dans[i]:
                    fin = suite(i + 1, [x for x in libres if x != r])
                    if fin is not None:
                        return [r, *fin]
            return None

        return suite(0, list(rangs))

    def _bouger(self, gene, index: int):
        """Un petit pas : une unite passe d'une MP a l'autre, ou une MP cede
        toutes les siennes a une autre de sa ligne."""
        rng = self._random
        compte: dict = {}
        for r in gene:
            compte[r] = compte.get(r, 0) + 1
        riches = [r for r, n in compte.items() if n > 1]
        if len(compte) > 1 and riches and rng.random() < 0.5:
            de = rng.choice(riches)
            vers = rng.choice([r for r in compte if r != de])
            compte[de] -= 1
            compte[vers] += 1
        else:
            places = self._associer(compte, index)
            i = rng.randrange(len(places))
            neuf = rng.choice(self._lignes[index][i])
            if neuf in compte:
                return gene
            compte[neuf] = compte.pop(places[i])
        return tuple(sorted(r for r, n in compte.items() for _ in range(n)))

    def _mutate(self, genome):
        rng = self._random
        genes = list(genome)
        for index, gene in enumerate(genes):
            if rng.random() >= self.settings.mutation_rate:
                continue
            if self._lignes[index] is not None:
                for _ in range(rng.randint(1, 3)):
                    gene = self._bouger(gene, index)
                genes[index] = gene
                continue
            units = list(gene)
            for _ in range(rng.randint(1, min(3, len(units)))):
                units[rng.randrange(len(units))] = rng.randrange(len(self.pools[index]))
            genes[index] = self._trim(tuple(sorted(units)), index)
        if tuple(genes) == genome:
            index = rng.randrange(len(genes))
            genes[index] = self._random_gene(index)
        return tuple(genes)

    def _improve(self, genome):
        rng = self._random
        index = rng.randrange(len(genome))
        gene = genome[index]
        position = rng.randrange(len(gene))
        best, best_key = genome, self._measure(genome)[1].key
        for _ in range(self.settings.local_tries):
            if self._lignes[index] is not None:
                essai = self._bouger(gene, index)
            else:
                units = list(gene)
                units[position] = rng.randrange(len(self.pools[index]))
                essai = self._trim(tuple(sorted(units)), index)
            variant = genome[:index] + (essai,) + genome[index + 1:]
            key = self._measure(variant)[1].key
            if key < best_key:
                best_key, best = key, variant
        return best


class EvolverLignes(_ParLignes, Evolver):
    pass


class EvolverEnsembleLignes(_ParLignes, EvolverEnsemble):
    def perdues(self, genome) -> int:
        """MP qu'une piece reglee perd en passant aux petites pieces."""
        return sum(len(set(gene)) - len(petit)
                   for gene, petit, x in zip(genome, self._reduit(genome), self._lignes)
                   if x is not None)


async def evoluer(demande: str, avancer) -> str:
    """Cherche une recette qui tient les conditions (pourcentages de precraft)."""
    d = json.loads(demande)
    plan = plans[int(d["plan"])]
    try:
        projet = _projet_evolver(d, marge=True)
    except EchelleError as exc:
        return json.dumps({"erreur": str(exc)}, ensure_ascii=False)
    reglages = Settings.from_project(
        projet, plan, max_distinct=int(d.get("variete", 0)),
        time_limit=float(d.get("duree", 20)), stop_when_satisfied=bool(d.get("tot")))
    if not reglages.active_conditions:
        return json.dumps({"erreur": "aucune condition : ajoute au moins une caractéristique"})
    manquent = reglages.unreachable()
    if manquent:
        return json.dumps({"erreur": f"{plan.full_label} ne porte pas "
                           + ", ".join(c.stat.label for c in manquent)}, ensure_ascii=False)
    try:
        choix = int(d.get("race") or 0)
        race = RACES.get(choix)
        petit = plans[int(d["petit"])] if d.get("petit") is not None else None
        pools, lignes = _catalogues(d, plan, projet, choix, petit)
        if lignes:
            moteur = (EvolverEnsembleLignes(reglages, pools, petit) if petit
                      else EvolverLignes(reglages, pools))
            moteur.poser_lignes(lignes)
        else:
            moteur = EvolverEnsemble(reglages, pools, petit) if petit else Evolver(reglages, pools)
    except EvolverError as exc:
        return json.dumps({"erreur": str(exc)}, ensure_ascii=False)
    stock = _stock(d)
    if stock is not None:
        if petit:
            n_grandes, n_petites = _a_faire(d, plan, petit)

            def unites(genome):
                compte: dict = {}
                _unites(genome, moteur.pools, compte, n_grandes)
                # Les petites pieces : (rang, quantite) apres reduction
                for pool, gene in zip(moteur.pools, moteur._reduit(genome)):
                    for rang, q in gene:
                        cle = pool[rang].legacy_key
                        compte[cle] = compte.get(cle, 0) + q * n_petites
                return compte
        else:
            n_grandes = _a_faire(d, plan, None)[0]

            def unites(genome):
                compte: dict = {}
                _unites(genome, moteur.pools, compte, n_grandes)
                return compte
        _brider(moteur, stock, unites)
    if lignes and petit:
        # Les petites pieces gardent toutes les MP demandees
        _penaliser(moteur, moteur.perdues)
    if race is None and choix != MARAUDEUR:
        # Race indifferente : le pays est libre, mais un seul
        _penaliser(moteur, lambda x: _hors_pays(x, moteur.pools))

    await _derouler(moteur, reglages, avancer,
                    lambda s: _rendu_evo(s, d, plan, petit, projet, stock, choix))
    if moteur.best is None:
        return json.dumps({"erreur": "aucune recette trouvée"})
    if lignes and petit and moteur.perdues(tuple(
            tuple(sorted(r for r, m in enumerate(pool) for i in case
                         if i.material is m for _ in range(i.quantity)))
            for pool, case in zip(moteur.pools, moteur.best.recipe.slots))):
        return json.dumps({"erreur": "les petites pièces n'ont pas assez d'unités pour garder "
                           "toutes les MP demandées : demande-en moins"}, ensure_ascii=False)
    return json.dumps(_rendu_evo(moteur.best, d, plan, petit, projet, stock, choix),
                      ensure_ascii=False)


def _rendu_evo(solution, d, plan, petit, projet, stock, choix) -> dict:
    """Le resultat de l'Armurerie pour `solution`, ou {"erreur": ...} si le
    jeu ou le hall la refuserait."""
    recette = solution.recipe
    melange = _pays_recette(recette) if choix != MARAUDEUR else set()
    if len(melange) > 1:
        return {"erreur": "Aucune recette d'un seul pays trouvée (le jeu refuse de mélanger "
                + " et ".join(sorted(e.label for e in melange)) + ") : choisis une race, "
                "ou assouplis les conditions."}
    recette.comment = _signature("l'Armurerie", d)
    # La MP d'OP choisie dans le formulaire, ajoutee telle quelle : son effet
    # tient du hasard, la recherche n'en a pas tenu compte.
    recette.bonus = "" if petit else _bonus(plan, d)
    if stock is not None:
        n_grandes, n_petites = _a_faire(d, plan, petit)
        faites = ([(recette, n_grandes), (_petite(recette, petit), n_petites)]
                  if petit else [(recette, n_grandes)])
        trop = _exces_recettes(faites, stock)
        if trop:
            return json.loads(_hall_insuffisant(trop))
    if petit:
        petite = _petite(recette, petit)
        ensemble_ = _pieces_ensemble(recette, petite, rite=bool(d.get("rite")),
                                     qformule=int(d.get("qformule", 0)), d=d)
        manque = {}
        for x in ensemble_:
            for c in projet.conditions:
                if not c.is_set:
                    continue
                v = x["precraft"].get(c.stat.value)
                # Pas de NaN : JSON.parse le refuse
                ecart = 100.0 if v is None else deficit(c, v)
                if ecart > tolerance_for(c):
                    manque[c.stat.label] = max(manque.get(c.stat.label, 0),
                                               _ecart_echelle(plan, c, ecart, d))
        return {
            "verdict": solution.score.describe(), "cle": list(solution.score.key),
            "manque": [[k, v] for k, v in manque.items()],
            "generations": solution.generation,
            "recette": _vers_page(recette),
            "ensemble": ensemble_,
            "kc": kc.dumps(recette), "kc_petit": kc.dumps(petite),
        }
    try:
        r = _craft(recette, postcraft.get(plan.id, recette.option),
                   rite=bool(d.get("rite")), formula_quality=int(d.get("qformule", 0)))
    except PostcraftError:
        r = _craft(recette, None)
    pourcent = _pourcents(plan, r.precraft, d) if d.get("echelle") == "pct" else {}
    for s in r.dropped:
        if s in pourcent:
            pourcent[s] = 0.0
    return {
        "verdict": solution.score.describe(), "cle": list(solution.score.key),
        "manque": [[c.stat.label, _ecart_echelle(plan, c, ecart, d)]
                   for c, ecart in solution.unmet(projet.conditions)],
        "generations": solution.generation,
        "recette": _vers_page(recette),
        "resultat": {"precraft": _nombres(r.precraft), "postcraft": _nombres(r.postcraft),
                     "pourcent": _nombres(pourcent),
                     "perdues": sorted(s.value for s in r.dropped)},
        "kc": kc.dumps(recette),
    }


async def bijouter(demande: str, avancer) -> str:
    """Cherche une parure dont les totaux tiennent les conditions."""
    d = json.loads(demande)
    plan = plans[int(d["plan"])]
    formules_ = postcraft.get(plan.id, 0)
    if formules_ is None:
        return json.dumps({"erreur": f"aucune formule de postcraft pour {plan.full_label}"})
    projet = _projet(d)
    reglages = JewelerSettings.from_project(
        projet, plan, formules_, count=int(d.get("nombre", 10)),
        max_distinct=int(d.get("variete", 0)),
        time_limit=float(d.get("duree", 30)),
        stop_when_satisfied=bool(d.get("tot")))
    if not reglages.active_conditions:
        return json.dumps({"erreur": "aucune condition : ajoute au moins une caractéristique"})
    manquent = reglages.unreachable()
    if manquent:
        return json.dumps({"erreur": f"{plan.full_label} ne produit pas "
                           + ", ".join(c.stat.label for c in manquent)})

    try:
        pools = build_pools(plan, database, filters=projet.filters,
                            master=projet.master_filter,
                            use_ignored=projet.use_ignored,
                            min_quality=projet.min_quality)
        pools = _filtrer(pools, plan, d.get("liste_ecartes", ()),
                         set(d["permis"]) if d.get("permis") is not None else None,
                         projet.use_ignored)
        # "race" est deja la race decorative de chaque bijou : "pays" ici
        choix = int(d.get("pays") or 0)
        race = RACES.get(choix)
        if choix != MARAUDEUR:
            pools = _du_pays(pools, plan, race)
        moteur = Jeweler(reglages, pools)
    except (JewelerError, EvolverError) as exc:
        return json.dumps({"erreur": str(exc)}, ensure_ascii=False)
    stock = _stock(d)
    if stock is not None:
        def unites(parure):
            compte: dict = {}
            for bijou in parure:
                _unites(bijou, moteur.pools, compte)
            return compte
        _brider(moteur, stock, unites)
    if race is None and choix != MARAUDEUR:
        # Pays libre, mais un seul par bijou : chacun est un craft a part
        _penaliser(moteur, lambda parure: sum(_hors_pays(b, moteur.pools) for b in parure))

    await _derouler(moteur, reglages, avancer,
                    lambda p: _rendu_bij(p, d, projet, stock, choix))
    if moteur.best is None:
        return json.dumps({"erreur": "aucune parure trouvée"})
    return json.dumps(_rendu_bij(moteur.best, d, projet, stock, choix), ensure_ascii=False)


def _rendu_bij(parure, d, projet, stock, choix) -> dict:
    """Le resultat de la Bijouterie pour `parure`, ou {"erreur": ...} si le
    jeu ou le hall la refuserait."""
    melange = set().union(*(_pays_recette(r) for r in parure.jewels
                            if choix != MARAUDEUR and len(_pays_recette(r)) > 1))
    if melange:
        return {"erreur": "Aucune parure d'un seul pays par bijou trouvée (le jeu refuse de mélanger "
                + " et ".join(sorted(e.label for e in melange)) + ") : choisis une race, "
                "ou assouplis les conditions."}
    if stock is not None:
        trop = _exces_recettes([(r, 1) for r in parure.jewels], stock)
        if trop:
            return json.loads(_hall_insuffisant(trop))
    conditions = projet.conditions
    for r in parure.jewels:
        r.comment = _signature("la Bijouterie", d)
    return {
        "verdict": parure.score.describe(), "cle": list(parure.score.key),
        "manque": [[c.stat.label, ecart] for c, ecart in parure.unmet(conditions)],
        "distincts": parure.distinct_jewels(),
        "generations": parure.generation,
        "totaux": _nombres(parure.totals),
        "bijoux": [_vers_page(r) for r in parure.jewels],
        "valeurs": [_nombres(v) for v in parure.per_jewel],
        # Par bijou, ce que le jeu met a zero (3 meilleures gardees par groupe)
        "perdues": [sorted(s.value for g in JEWEL_GROUPS for s in g if v.get(s, 0.0) == 0.0)
                    for v in parure.per_jewel],
        "races": list(parure.races),
        "courses": shopping_list(parure),
        "kc": [kc.dumps(r) for r in parure.jewels],
    }
