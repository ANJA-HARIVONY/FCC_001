# Rapport de sécurité — FCC_001

**Date :** 28 décembre 2026  
**Périmètre :** application Flask « Atención al Cliente », déploiement Docker (Gunicorn + MariaDB, Nginx optionnel)  
**Méthode :** revue du code, des fichiers Docker, des dépendances, puis contrôles live après démarrage des conteneurs (en-têtes, cookies, ports, journaux, pages login / phpMyAdmin). Le fichier `.env` n’a pas été lu.  
**Stack observée (après remédiation immédiate, ~10:21) :** `fcc_001_app` (healthy, `0.0.0.0:8089`), `fcc_001_mariadb` (healthy, port hôte non publié). phpMyAdmin arrêté. Nginx non démarré. Compose utilisé : `docker-compose.yml` seul, image reconstruite (`--build`).

---

## 1. Synthèse

L’application dispose déjà d’un socle de sécurité sérieux : authentification globale, CSRF, hachage Werkzeug, cookies `HttpOnly` / `SameSite=Lax`, en-têtes HTTP, utilisateur Docker non-root, validation de `SECRET_KEY` en production.

Après la remédiation immédiate, les écarts **critiques live** sont traités. Restent bloquants pour une exposition Internet :

| Gravité | Nombre | Exemples |
|---|---|---|
| Critique | 0 live | C1–C4 traités ; remplacer encore `DEFAULT_ADMIN_PASSWORD` dans `.env` avant un reset de volume |
| Élevée | 10 | Pas de HTTPS, brute-force login, politique de mot de passe, Flask/Werkzeug encore anciens |
| Moyenne | 13 | Logout en GET, uploads sans contrôle du contenu, session d’un compte désactivé |
| Faible | 8 | Journaux navigateur, pages 404/500 non branchées, CSP `unsafe-inline` |

**Verdict :** le plan immédiat (section 8, points 1 à 8) a été appliqué et revérifié en live. L’instance tourne en production (`FLASK_ENV=production`, `DEBUG=False`, `LOG_LEVEL=INFO`), phpMyAdmin et MariaDB ne sont plus publiés. Elle reste en **HTTP** : ne pas l’exposer sur Internet tant que HTTPS, le rate-limit login et les autres points de court terme ne sont pas traités.

**Contrôles live après remédiation :**
- En-têtes CSP / nosniff / frame / Referrer-Policy / Permissions-Policy présents
- Cookie de session `HttpOnly` + `SameSite=Lax`, **sans** `Secure` (`SESSION_COOKIE_SECURE=false` dans l’environnement live), **sans** HSTS
- CSRF : `POST /login` sans jeton rejeté (redirection `/login`, log `The CSRF token is missing`)
- `/` : redirection login si non authentifié
- Open redirect corrigé : `GET /set_language/es` + `Referer: https://evil.example/` → `Location: /`
- Page login : pas de traceback ni de debugger visible
- phpMyAdmin : `http://127.0.0.1:8081/` → connexion refusée
- MariaDB : plus de bind hôte (`PortBindings` vide) ; port 3307 fermé
- Gunicorn **23.0.0**, Flask 3.0.0
- Aucun compte parmi les 32 opérateurs n’a le mot de passe `admin`

---

## 2. Ce qui est déjà en place

### Authentification et session

- Porte globale `require_authentication()` : seules `login`, `set_language` et les fichiers `static` sont accessibles sans session.
- Connexion par e-mail (insensible à la casse), téléphone ou nom unique. Compte `actif=False` refusé à la connexion.
- Mots de passe : `werkzeug.security.generate_password_hash` / `check_password_hash` uniquement.
- Session : durée max. 12 h, inactivité 30 min, alerte 2 min (`session-timeout.js`, `POST /api/session/ping`).
- Cookies : `HttpOnly`, `SameSite=Lax`. `Secure` activé par défaut en production (`SESSION_COOKIE_SECURE`).
- Redirection `next` filtrée par `_safe_redirect_target` (même hôte, schémas `http`/`https`).
- Un superadmin ne peut pas désactiver son propre compte.

### CSRF et XSS côté serveur

- `CSRFProtect` actif sur toutes les mutations. Formulaires : `{{ csrf_token() }}`. `fetch` : en-tête `X-CSRFToken` via `js/csrf.js`.
- Aucun `|safe` dans les templates. `nl2br` et `informe_prose` échappent avant d’injecter du HTML.
- Message de cabecera affiché via `{{ mensaje_info_texto }}` (échappement Jinja).

### Droits

- `@admin_required` : Materiales, Instalaciones, fiches técnico / AC.
- `@superadmin_required` : Usuarios, Trazabilidad, Base de datos.
- Incidencias : `apply_incident_visibility` / `user_can_access_incident`.
- Export SQL et vérification BDD réservés au superadmin.

### En-têtes HTTP (`apply_security_headers`)

- `X-Content-Type-Options: nosniff`
- `X-Frame-Options: SAMEORIGIN`
- `Referrer-Policy: strict-origin-when-cross-origin`
- `Permissions-Policy` (géoloc limitée, micro/caméra/paiement coupés)
- `Content-Security-Policy` (`frame-ancestors 'none'`, `form-action 'self'`)
- `Strict-Transport-Security` uniquement si `request.is_secure`

### Docker (image)

- Build multi-étapes, image `python:3.11-slim-bookworm`.
- Processus applicatif sous `appuser` (uid 1000), pas root.
- `.dockerignore` exclut `.env`, `tests/`, `*.db`, certificats.
- Production : `DEBUG = False`, Gunicorn (pas le serveur de debug Flask).
- `SECRET_KEY` obligatoire, refus des placeholders et des clés &lt; 32 caractères.

### Intégrations

- Bitrix24, RADIUS, Gemini : lecture / cache, messages d’erreur en espagnol si le flag est off.
- Ping RADIUS : IPv4 validée (`_safe_ipv4`) avant `subprocess`.
- Gemini : clé dans l’en-tête `x-goog-api-key`, pas dans l’URL.

### Secrets dans Git

- `.env` est ignoré et **non suivi**.
- `.env.example` ne contient que des placeholders.

---

## 3. Journaux encore visibles

Demande explicite : vérifier s’il reste des logs qui s’affichent.

### 3.1 Côté serveur (runtime applicatif)

Dans `core/app.py`, le runtime métier n’utilise plus `print()`. Les traces passent par le logger `fcc_001` / `app.logger`. C’est conforme à la règle projet.

Restent toutefois des sorties **hors UI**, visibles dans `docker compose logs` ou en local :

| Source | Ce qui s’affiche | Risque |
|---|---|---|
| `docker-entrypoint.sh` | Bannière, `FLASK_ENV`, `DB_HOST`, `DB_NAME`, port, workers | Faible (pas de mot de passe) |
| `docker-entrypoint.sh` | `Opérateurs: N` | Faible (plus d’identifiants par défaut) |
| `docker-entrypoint.sh` | Exceptions Python (`Erreur: {e}`, `Erreur initialisation: {e}`) | Moyen : peut recopier un message MariaDB |
| `wait_for_db` | `print(f'Tentative {attempt}: {e}')` | Moyen : détail de connexion |
| Gunicorn | Access log (`logs/gunicorn_access.log`) + stdout (`capture_output = True`) | Faible à moyen : la ligne de requête peut contenir des filtres (noms, téléphones) |
| `LOG_LEVEL=DEBUG` dans `docker-compose.local.yml` | Journaux verbeux | Acceptable en local uniquement |
| `start_app.py` | `print(...)` et `debug=True` | Local hors Docker uniquement |
| `core/app.py` `if __name__ == '__main__'` | `app.run(debug=True, host='0.0.0.0')` | Dangereux si ce point d’entrée est utilisé hors Docker |
| `logging.warning('Bitrix24 API: %s', e)` | Exception urllib | Moyen : l’URL du webhook Bitrix peut apparaître dans le message |
| RADIUS | `logger.warning('RADIUS HTTP error: %s', exc)` | Moyen : selon l’exception, l’URL `sysapi.php?apiuser=…&apipass=…` peut fuiter |

`PYTHONFAULTHANDLER=1` dans le Dockerfile envoie une traceback sur stderr en cas de crash. Utile au diagnostic, visible dans les logs Docker.

### 3.2 Côté navigateur (console)

Il n’y a plus de `console.log` ni de `console.debug` dans le code métier. Il reste des **`console.error` / `console.warn`** en cas d’échec réseau ou d’API :

- `presentation/templates/dashboard.html` (init graphiques, chargement des données)
- `presentation/templates/incidents.html`, `usuarios.html`, `nouveau_incident.html`
- `presentation/templates/clients.html` (presse-papiers)
- `presentation/static/js/notifications.js`
- `presentation/static/js/materiales-salida-form.js`
- `presentation/static/js/print-report.js`

Ces messages n’affichent pas de mot de passe. Ils restent visibles dans la console du navigateur (F12). Ce n’est pas une fuite de secret, mais ce sont encore des logs affichés côté client.

### 3.3 Pages d’erreur

Les templates `errors/404.html` et `errors/500.html` existent, mais **aucun** `@app.errorhandler(404)` ni `@app.errorhandler(500)` n’est enregistré. **Live :** `GET /dashboard` renvoie la page Werkzeug par défaut en anglais (`404 Not Found`), sans traceback. L’instance est désormais en `DEBUG=False`.

### 3.4 Contrôle live des journaux (conteneur démarré)

Observé dans `docker logs fcc_001_app` au redémarrage après remédiation (~10:19) :

- Bannière + `FLASK_ENV: production`, `DB_HOST`, `DB_NAME`, port, workers
- `Opérateurs: 32` — plus de mention d’identifiants par défaut
- Compteur clients encore écrit dans les logs
- Connexion MariaDB : hôte seulement, pas d’URI complète (conforme)
- Gunicorn 23.0.0 démarre en `INFO` (plus de lignes `[DEBUG] GET /login`)

Fichiers dans le volume `/app/logs` :

| Fichier | Taille | Contenu observé |
|---|---|---|
| `gunicorn_access.log` | 16 Mo | Ligne de requête, IP, user-agent, referer |
| `gunicorn_error.log` | 204 Mo | Historique DEBUG conservé dans le volume ; les nouvelles lignes sont `INFO` |
| `app.log` | 330 o | Présent : handler fichier actif en production |

La rotation / purge de `gunicorn_error.log` reste le point 19 (court terme).

Page login dans le navigateur : pas de bandeau debug.

### 3.5 Conclusion journaux

- UI métier : pas de dump de debug, pas de `print()` runtime dans `core/`.
- Docker live : plus de `admin/admin` au démarrage ; `FLASK_ENV=production`.
- Nouvelles traces Gunicorn en `INFO`.
- Volume de logs : `gunicorn_error.log` à 204 Mo, sans rotation observée.
- Navigateur : `console.error` / `console.warn` encore présents dans le code.

---

## 4. Vulnérabilités et écarts

### 4.1 Critique

#### C1 — Compte superadmin par défaut `admin` / `admin`

`ensure_default_admin_operateur()` crée un superadmin si la table est vide.

**État après remédiation :** en production, `DEFAULT_ADMIN_PASSWORD` est obligatoire, distinct de `admin`, et d’au moins 12 caractères. Compose exige la variable. Les logs n’affichent plus les identifiants. Live : aucun des 32 comptes n’a le mot de passe `admin`. L’environnement injecté contient encore un `DEFAULT_ADMIN_PASSWORD` trop court ; il n’est pas utilisé tant que la table `operateur` n’est pas vide, mais il faut le remplacer dans `.env` avant tout reset de volume.

#### C2 — phpMyAdmin publié sans authentification applicative supplémentaire

À l’audit, `docker-compose.yml` publiait `${PHPMYADMIN_PORT:-8081}:80` sur toutes les interfaces. phpMyAdmin s’appuie uniquement sur les identifiants MariaDB.

**Live (après remédiation) :** le conteneur phpMyAdmin est arrêté ; `http://127.0.0.1:8081/` refuse la connexion. En production, le service n’est démarré qu’avec `--profile with-pma` et n’écoute que sur `127.0.0.1`.

#### C3 — MariaDB publié sur l’hôte

À l’audit, le port `${DB_PORT_EXTERNAL:-3307}:3306` était ouvert. Avec les mots de passe par défaut (C4), la base était accessible hors du réseau Docker.

**Live (après remédiation) :** MariaDB healthy, aucun port hôte publié. Accès uniquement via `fcc_network`. Le overlay local republie `127.0.0.1:3307`.

#### C4 — Mots de passe MariaDB par défaut

À l’audit, Compose utilisait des fallbacks faibles (`rootpassword`, `fcc_password`) et `core/app.py` retombait sur `toor`.

**État après remédiation :** Compose exige `DB_PASSWORD` (`${DB_PASSWORD:?…}`). `MYSQL_ROOT_PASSWORD` prend `DB_ROOT_PASSWORD` s’il est défini, sinon `DB_PASSWORD`. Le fallback `toor` a été retiré de `core/app.py`. Live : mot de passe BDD présent, longueur 13, hors liste des valeurs faibles connues.

---

### 4.2 Élevée

#### E1 — XSS stocké via `innerHTML` (données client / incidencia)

À l’audit, plusieurs écrans injectaient des champs métier dans le DOM **sans échappement** :

| Fichier | Donnée non échappée |
|---|---|
| `presentation/templates/nouveau_incident.html` | `client.nom`, `telephone`, `ville`, `adresse` |
| `presentation/static/js/materiales-salida-form.js` | nom / téléphone client et destinataire |
| `presentation/templates/dashboard.html` | `client.intitule` (rafraîchissement AJAX) |
| `presentation/templates/fiche_incident.html` | `data.client.nom`, `adresse`, `ville`, `r.ip`, `r.error` |

Tout utilisateur pouvant créer un client ou une incidencia peut stocker du HTML/JS. Un collègue qui ouvre la recherche ou le dashboard exécute le script dans sa session (vol de session CSRF, actions au nom de la victime). La CSP actuelle autorise `'unsafe-inline'`, donc elle ne bloque pas ce scénario.

**État après remédiation :** les quatre fichiers listés échappent désormais les champs métier (`escapeHtml`) avant `innerHTML`. `modifier_incident.html` et `notifications.js` étaient déjà corrects.

#### E2 — Gunicorn 21.2.0 : HTTP request smuggling (CVE-2024-1135) — corrigé

**État après remédiation :** `gunicorn==23.0.0` dans `requirements.txt` et dans l’image reconstruite. Nginx n’est toujours pas devant l’app (court terme / HTTPS).

#### E3 — Dépendances Python obsolètes (CVE connues)

Versions installées / épinglées au moment de l’audit :

| Paquet | Version | Correctif minimal indicatif | Notes |
|---|---|---|---|
| Flask | 3.0.0 | 3.1.3 | CVE-2026-27205 (cache / `Vary: Cookie`) |
| Werkzeug | 3.0.1 | 3.1.x récente | Plusieurs CVE 2024–2026 |
| Jinja2 | 3.1.2 | 3.1.6 | XSS `xmlattr`, sandbox (surtout si templates non fiables) |
| cryptography | 41.0.7 | 43+ | Plusieurs CVE |
| gunicorn | 23.0.0 (après remédiation) | 22.0.0 | CVE-2024-1135 corrigée |

Les templates FCC sont maîtrisés, donc le risque Jinja2 sandbox est plus faible. Flask / Werkzeug / Jinja2 / cryptography doivent encore être mis à jour avant exposition. Gunicorn est à 23.0.0.

#### E4 — Pas de HTTPS dans le déploiement par défaut

- L’app est publiée en HTTP sur `8089`.
- Nginx n’est démarré qu’avec le profil `with-nginx`.
- Le bloc HTTPS de `docker/nginx/nginx.conf` est commenté.
- En production, `SESSION_COOKIE_SECURE=true` : sans HTTPS, le cookie de session n’est pas envoyé (login cassé) **ou** l’exploitant désactive `Secure` et les cookies circulent en clair.

**Live (28/12) :** `curl -sI http://127.0.0.1:8089/login` → `Set-Cookie: session=…; HttpOnly; Path=/; SameSite=Lax` (pas de `Secure`). Pas d’en-tête `Strict-Transport-Security`. Processus : `SESSION_COOKIE_SECURE=False`. Port 80 / 443 : aucun service Nginx.

**Correctif :** TLS obligatoire (Let’s Encrypt ou certificat interne), redirection HTTP→HTTPS, `SESSION_COOKIE_SECURE=true`.

#### E5 — Absence de `ProxyFix`

Nginx envoie `X-Forwarded-Proto`, mais Flask ne fait pas confiance à ces en-têtes. Derrière Nginx :

- `request.is_secure` reste faux → HSTS jamais posé par l’application ;
- `request.remote_addr` peut être l’IP du proxy (audit, journaux CSRF) ;
- CSRF SSL strict peut se comporter de façon incorrecte.

**Correctif :** `werkzeug.middleware.proxy_fix.ProxyFix` uniquement si le proxy est de confiance.

#### E6 — Pas de limitation des tentatives de connexion

`POST /login` n’a ni délai, ni compteur, ni CAPTCHA, ni verrouillage. Combiné à C1 et à une politique de mot de passe faible (E7), le brute-force est réaliste.

Les messages distinguent aussi « compte désactivé » et « identifiants incorrects » (énumération de comptes).

#### E7 — Politique de mot de passe insuffisante

- Profil : minimum **6** caractères.
- Création / édition utilisateur : **aucune** longueur minimale (n’importe quelle chaîne non vide à la création).
- Pas de contrôle de complexité, pas d’interdiction des mots de passe courants.
- Changement dans Perfil : l’ancien mot de passe n’est pas demandé.

#### E8 — Compte désactivé encore accepté tant que la session vit

`load_user()` recharge l’opérateur sans vérifier `actif`. Un utilisateur désactivé conserve l’accès jusqu’à expiration (12 h / 30 min) ou déconnexion.

#### E9 — « Recordarme » (7 jours) vs timeout absolu 12 h

`REMEMBER_COOKIE_DURATION = 7 jours`. Après expiration de la session Flask, Flask-Login peut reconnecter via le cookie remember. Le timeout absolu de 12 h est alors contourné.

#### E10 — Base SQLite versionnée dans Git

**État après remédiation :** `config.py` et `instance/gestion_client.db` ont été retirés de l’index (`git rm --cached`). Les fichiers restent sur disque et sont ignorés. L’historique Git peut encore contenir l’ancienne base : considérer ces données comme exposées si le dépôt a été partagé. Le commit n’a pas été créé.

#### E11 — Photos d’installation lisibles par tout utilisateur connecté

`GET /uploads/instalaciones/<filename>` est seulement `@login_required`. Le nom contient un UUID, mais tout compte authentifié qui obtient l’URL voit la photo, y compris hors de sa ciudad. Les photos matériel sont correctement limitées à l’admin. Les avatars sont dans `/static/avatars/` donc **publics sans authentification**.

**Live :** `HEAD /static/avatars/avatar_1.png` → `200`, `Content-Type: image/png`, 521024 octets, sans cookie de session. `HEAD /uploads/firmas/firma_1.png` sans session → `302` vers login (correct).

#### E12 — Ping client sans validation IPv4

`verificar_cliente` passe `client.ip_router` / `ip_antea` à `subprocess` **sans** `_safe_ipv4`. L’appel en liste d’arguments évite l’injection shell classique, mais :

- une valeur non-IP peut faire pinger un hôte arbitraire depuis le conteneur (le binaire `ping` est installé) ;
- 10 paquets × 2 cibles × timeout 30 s : déni de service possible ;
- la sortie brute du ping est renvoyée au navigateur.

Le service RADIUS valide déjà l’IPv4. La route `/clients/<id>/verificar` doit faire de même, et n’accepter que des adresses attendues (idéalement privées / CPE).

---

### 4.3 Moyenne

| Id | Constat | Détail |
|---|---|---|
| M1 | Logout en GET | `/logout` sans CSRF. Un site tiers peut déconnecter l’utilisateur (`<img src=.../logout>`). |
| M2 | Open redirect `set_language` | **Corrigé.** `_safe_redirect_target(request.referrer)`. Live : `Referer: https://evil.example/` → `Location: /`. |
| M3 | Uploads : extension seulement | Avatar, photos matériel et installation : contrôle d’extension, pas des magic bytes (la firma PNG le fait). Un fichier HTML/JS renommé `.jpg` peut être stocké. |
| M4 | `CREATE DATABASE` par concaténation | `DB_NAME` interpolé dans le SQL (`core/app.py` et `docker-entrypoint.sh`). Risque si la variable est contrôlée. |
| M5 | Export BDD : exception brute | `flash(f'Error al exportar… {str(e)}')` et JSON `str(e)` sur `/base-de-datos/verificar`. |
| M6 | Image Docker trop large | `default-mysql-client`, `iputils-ping`, `curl` en production. Surface d’attaque et outils d’exfiltration. |
| M7 | Durcissement Compose absent | Pas de `read_only`, `cap_drop`, `no-new-privileges`, `security_opt`. Healthcheck sur `/` (redirige vers login). |
| M8 | `COPY . /app/` | Tout le contexte non ignoré entre dans l’image (`config.py`, scripts, migrations). `.env` est exclu. |
| M9 | Instance live en développement | **Corrigé pour le mode.** Live : `FLASK_ENV=production`, `DEBUG=False`, `LOG_LEVEL=INFO`. Cookies toujours sans `Secure` tant que HTTPS n’est pas en place. |
| M10 | `FLASK_ENV` par défaut `development` | Dans `core/app.py`, si la variable manque, l’app charge `DevelopmentConfig` (`DEBUG=True`, clé `dev-secret-key-…`). |
| M11 | En-têtes incohérents | App : `X-Frame-Options: SAMEORIGIN` vs CSP `frame-ancestors 'none'`. Nginx ajoute `X-XSS-Protection` (obsolète). |
| M12 | Pas de `Cache-Control: private` sur le HTML authentifié | Seul `/static/` est marqué public. Utile derrière un proxy cache (lié à CVE-2026-27205). |
| M13 | Identifiants RADIUS dans l’URL | `sysapi.php?apiuser=&apipass=` : journaux proxy, historique, exceptions. |
| M14 | Écriture de schéma à chaque requête | `require_authentication` appelle une longue liste de `ensure_*` avant chaque requête. Charge et surface d’erreur, pas une faille directe. |

---

### 4.4 Faible

| Id | Constat |
|---|---|
| F1 | CSP : `'unsafe-inline'` sur scripts et styles (contrainte des templates actuels). |
| F2 | Message CSRF JSON en anglais : `CSRF token missing or invalid`. |
| F3 | Pages 404/500 présentes mais non enregistrées. |
| F4 | Healthcheck Docker `curl -f http://localhost:5001/` : dépend d’une redirection login. |
| F5 | `SQLALCHEMY_RECORD_QUERIES = True` en config de base. |
| F6 | Routes historiques `/operateurs` encore actives (superadmin). |
| F7 | `ensure_legacy_admins_promoted_to_superadmin` s’exécute dans `before_request` (dont IP). |
| F8 | Journaux Gunicorn : format incluant referer et user-agent. |

---

## 5. Protocoles et bonnes pratiques — grille de contrôle

| Contrôle | État | Commentaire |
|---|---|---|
| Authentification obligatoire | Conforme | Gate globale |
| Mots de passe hachés | Conforme | Werkzeug |
| CSRF formulaires + fetch | Conforme | Token + `csrf.js` |
| Cookies HttpOnly / SameSite | Conforme | `Secure` seulement si HTTPS réel |
| Session idle / absolue | Partiel | Remember-me 7 j et compte désactivé |
| Limitation brute-force | Non conforme | Aucun rate-limit |
| Politique de mot de passe | Non conforme | 6 caractères, création sans minimum |
| Autorisation par rôle | Conforme | admin / superadmin / visibilité 10.4 |
| En-têtes de sécurité | Partiel | Présents ; HSTS dépend de HTTPS + ProxyFix |
| CSP | Partiel | Présente, mais `unsafe-inline` |
| XSS templates serveur | Conforme | Pas de `\|safe`, `nl2br` échappe |
| XSS DOM (`innerHTML`) | Conforme | Écrans listés en E1 échappés |
| Secrets hors code | Conforme | `.env` OK ; fallbacks Compose et `toor` retirés |
| TLS | Non conforme | HTTP par défaut, HTTPS Nginx commenté |
| Moindre privilège Docker | Conforme | User non-root ; MariaDB et phpMyAdmin non publiés en production |
| Journalisation sans secrets | Partiel | Mots de passe non loggés ; URI Bitrix/RADIUS à risque |
| Uploads | Partiel | Taille + extension ; magic bytes incomplets |
| Sauvegardes | Partiel | Export SQL superadmin ; SQLite retiré de l’index Git, historique à purger si le dépôt a été partagé |
| Dépendances à jour | Partiel | Gunicorn 23.0.0 ; Flask / Werkzeug / Jinja2 / cryptography encore à monter (point 18) |
| Intégrations lecture seule | Conforme | Bitrix / RADIUS / Gemini |
| Messages d’erreur utilisateur | Partiel | Pages 500 propres si handler branché ; quelques `str(e)` |

---

## 6. Contrôles live Docker (28 décembre 2026, ~10:21, après remédiation)

| Contrôle | Résultat |
|---|---|
| Conteneurs | `fcc_001_app` healthy, MariaDB healthy, phpMyAdmin arrêté |
| Bind | `0.0.0.0:8089` seulement ; 8081 et 3307 fermés |
| Nginx | Non démarré |
| Flask / Gunicorn dans l’image | 3.0.0 / 23.0.0 |
| `DEBUG` | `False` |
| `FLASK_ENV` / `LOG_LEVEL` | `production` / `INFO` |
| `/login` | 200, CSP et en-têtes applicatifs présents, `Server: gunicorn` |
| `/` non authentifié | 302 vers `/login?next=…` |
| CSRF login | POST sans jeton → rejet, log `The CSRF token is missing` |
| `/set_language` + Referer externe | Redirection interne, plus d’open redirect |
| phpMyAdmin | Connexion refusée sur 8081 |
| Tests | 82 tests OK dans un conteneur isolé (`FLASK_ENV=testing`) |

Le port 8089 écoute encore sur toutes les interfaces, en HTTP.

---

## 7. Déploiement Docker — points d’attention

Fichiers examinés : `Dockerfile`, `docker-compose.yml`, `docker-compose.local.yml`, `docker-entrypoint.sh`, `config/gunicorn.conf.py`, `docker/nginx/nginx.conf`.

**Correct :**

- Image de production, Gunicorn, user non-root, healthcheck, volumes nommés, `.env` hors image.
- `SECRET_KEY` obligatoire à l’interpolation Compose.

**Après remédiation immédiate :** MariaDB et phpMyAdmin ne sont plus publiés, les fallbacks de mots de passe Compose sont retirés, Gunicorn est à 23.0.0, `FLASK_ENV=production` est injecté, les logs n’affichent plus `admin/admin`.

**Encore à traiter avant exposition Internet :**

1. Servir uniquement en HTTPS (Nginx ou équivalent) et ne plus exposer 8089 au public.
2. Mettre à jour Flask, Werkzeug, Jinja2, cryptography.
3. Healthcheck dédié (ex. route `/health` légère), pas `/`.
4. Retirer `mysql-client` de l’image runtime si le debug SQL n’est pas requis.
5. Activer le profil Nginx **avec** certificats, HSTS, et `ProxyFix` côté Flask.
6. Remplacer `DEFAULT_ADMIN_PASSWORD` dans `.env`.

Commande de production :

```bash
docker compose -f docker-compose.yml up -d --build
```

Commande locale (Windows / HTTP) :

```bash
docker compose -f docker-compose.yml -f docker-compose.local.yml up -d --build
```

Cette surcharge locale **ne doit pas** être utilisée en production : elle active le mode développement.

---

## 8. Plan de remédiation priorisé

### Immédiat (avant toute exposition)

1. ~~Passer l’instance live en `FLASK_ENV=production`, `LOG_LEVEL=INFO`, `DEBUG=False`.~~ **Fait.**  
2. ~~Changer le mot de passe du compte initial ; interdire `admin`/`admin` en production.~~ **Fait côté code et comptes live.** Remplacer encore `DEFAULT_ADMIN_PASSWORD` dans `.env` (valeur trop courte, inutilisée tant que des opérateurs existent).  
3. ~~Fermer phpMyAdmin (port 8081) et le port MariaDB (3307), tous deux ouverts en live.~~ **Fait.**  
4. ~~Définir des mots de passe BDD forts, sans fallback.~~ **Fait.**  
5. ~~Mettre Gunicorn ≥ 22 et reconstruire l’image (`--build`).~~ **Fait** (23.0.0).  
6. ~~Échapper toutes les données injectées en `innerHTML`.~~ **Fait** sur les écrans E1.  
7. ~~Corriger l’open redirect `/set_language` (confirmé live).~~ **Fait.**  
8. ~~Retirer `instance/gestion_client.db` (et idéalement `config.py`) du suivi Git.~~ **Fait** (`git rm --cached`, sans commit).

### Court terme

9. HTTPS + `ProxyFix` + cookies `Secure`.  
10. Rate-limit sur `/login` (ex. 5 échecs / 15 min / IP + identifiant).  
11. Mot de passe ≥ 12 caractères, y compris à la création ; demander l’ancien mot de passe dans Perfil.  
12. Invalider la session si `actif=False`.  
13. Aligner « Recordarme » sur la politique de session, ou le désactiver.  
14. Logout en POST + CSRF.  
15. Valider l’IPv4 dans `verificar_cliente`.  
16. Contrôler les magic bytes des uploads ; servir les avatars derrière authentification.  
17. Restreindre `/uploads/instalaciones/` à la visibilité métier.  
18. Monter Flask, Werkzeug, Jinja2, cryptography.  
19. Faire tourner / purger `gunicorn_error.log` (204 Mo) et activer une rotation.

### Moyen terme

20. Retirer `'unsafe-inline'` (nonces CSP) une fois les scripts inline réduits.  
21. Brancher les handlers 404/500.  
22. Durcir Compose (`cap_drop`, réseau interne).  
23. Journaliser Bitrix/RADIUS sans URL complète ni secret.  
24. Route `/health` pour Docker.  
25. Réduire les `console.error` aux messages utilisateur déjà prévus dans l’UI.

---

## 9. Vérifications effectuées

- Lecture : `Dockerfile`, Compose, entrypoint, Nginx, Gunicorn, `config.py`, `core/app.py` (auth, headers, uploads, ping, BDD), services RADIUS / Gemini / uploads, templates et JS principaux.
- Recherche : `print(`, `console.*`, `|safe`, CSRF, `subprocess`, secrets, routes.
- Git : `.env` non suivi ; `config.py` et `instance/gestion_client.db` retirés de l’index après l’audit.
- Dépendances : versions épinglées confrontées aux avis publics, puis reconfirmées dans le conteneur après rebuild (Flask 3.0.0, Gunicorn 23.0.0).
- Docker live : `docker compose ps`, `curl` sur 8089 / 8081, inspection ports, `docker logs`, fichiers `/app/logs`, navigateur sur `/login`.
- Tests : 82 tests OK dans un conteneur isolé.

---

## 10. Conclusion

FCC_001 n’est pas une application « ouverte » : l’authentification, le CSRF, les droits et une partie des en-têtes sont en place, et les contrôles live le confirment (cookies HttpOnly, CSRF login, routes métier redirigées vers login).

Le plan de remédiation immédiat a été appliqué : production, ports BDD/phpMyAdmin fermés, Gunicorn 23.0.0, XSS DOM des écrans E1, open redirect, secrets Git hors index. L’instance reste en HTTP, sans cookie `Secure`, avec Flask/Werkzeug/Jinja2/cryptography encore à mettre à jour, et un `gunicorn_error.log` historique de 204 Mo.

Les points 9 à 25 (court et moyen terme) n’ont pas été commencés.
