"""Italian."""

import re

from . import Language

PHRASES = {
    "needs_admin": "L'assistente va sistemato da chi gestisce Home Assistant.",
    "cannot_answer": "Non riesco a rispondere in questo momento. Riprova tra poco.",
    "took_too_long": "Ci ho messo troppo e mi sono fermato. Riprova tra poco.",
    "agent_interrupted": "L'assistente si è chiuso all'improvviso. L'ho riavviato: riprova.",
    "configuration_missing": "L'assistente non è ancora pronto. Riprova tra poco.",
    "spending_limit": "Abbiamo raggiunto il tetto di spesa di questo mese: la chat riparte il mese prossimo, o quando il tetto "
                      "viene alzato.",
    "interrupted": "Risposta interrotta.",
    "too_many_requests": "Troppe richieste in poco tempo: riprova tra qualche minuto.",
    "refused_message": "A questo messaggio non posso rispondere.",
    "no_answer": "Non mi è venuta una risposta. Riprova.",
    "refused_recording": "Questa registrazione non la posso trascrivere.",
    "refused_reading": "Questa risposta non la posso leggere.",
    "command_running": "Il comando è partito, ma non so ancora com'è finito.",
    "command_unknown": "Non so se il comando è arrivato: controlla prima di ripeterlo.",
    "wrong_token": "Accesso negato.",
    "internal_error": "Errore interno del servizio.",
    "bad_request": "Richiesta non valida.",
    "user_missing": "Manca l'utente.",
    "does_not_exist": "non esiste.",
    "entry": "Voce", "recipe": "Ricetta", "operation": "Modifica", "attachment": "Allegato", "photo": "Foto",
    "file": "File", "message": "Messaggio", "proposal": "Proposta", "media": "Immagine o filmato", "event": "Evento",
    "due_date": "Scadenza", "version": "Versione", "request": "Richiesta", "recent_change": "Una modifica recente da annullare",
    "database_unavailable": "L'archivio di casa non risponde. Riprova tra poco.",
    "conflict": "Qualcun altro sta scrivendo la stessa cosa. Riprova.",
    "conversation_gone": "Questa conversazione non esiste più: è stata eliminata. Aprine una nuova.",
    "conversation_busy": "Sto ancora rispondendo al messaggio di prima.",
    "delete_busy": "Sta ancora arrivando una risposta: aspetta che finisca, o fermala, poi elimina.",
    "busy": "Sto già rispondendo ad altri. Riprova tra un momento.",
    "message_too_long": "Il messaggio può avere al massimo {limit} caratteri.",
    "message_empty": "Il messaggio è vuoto.",
    "too_many_attachments": "Si possono allegare al massimo {limit} file.",
    "images_too_heavy": "Le immagini sono troppo pesanti: mandane meno alla volta.",
    "image_too_heavy": "L'immagine «{name}» supera 12 MB: riducila prima di mandarla in chat.",
    "file_too_large": "Il file supera 25 MB.",
    "file_empty": "Il file è vuoto.",
    "file_not_allowed": "Si possono caricare immagini JPEG, PNG, WebP e GIF, PDF e file di testo. Le foto HEIC vanno prima "
                        "convertite in JPEG.",
    "pdf_protected": "Il PDF è protetto da password e non si può leggere: va caricata una copia senza password.",
    "pdf_unreadable": "Il PDF non si apre: il file sembra rovinato. Va ricaricato, oppure servono le foto delle pagine.",
    "scan_busy": "Si sta già aprendo un'altra scansione: riprova tra poco.",
    "recording_too_large": "La registrazione supera gli 8 MB.",
    "recording_too_long": "La registrazione dura più di 3 minuti: detta un pezzo alla volta.",
    "recording_format": "La registrazione deve essere un WAV PCM a 16 bit, mono, 16 kHz.",
    "nothing_to_read": "In questa risposta non c'è niente da leggere.",
    "voice_missing": "Per {language} non c'è ancora una voce che legge. Una voce di Mistral si può scegliere nelle opzioni "
                     "dell'assistente.",
    "clip_too_large": "Il filmato è troppo grande.",
    "media_expired": "Frigate ha già eliminato questa registrazione, o non l'ha mai fatta.",
    "cameras_unavailable": "Frigate non risponde: le telecamere non si possono consultare adesso.",
    "secret_refused": "Sembra contenere una password, un PIN, un codice o una carta: non si salva. Va tenuto in un gestore di "
                      "password.",
    "title_empty": "Il titolo è vuoto.",
    "title_too_long": "Il titolo manca o è troppo lungo.",
    "keywords_limit": "Le parole chiave sono al massimo 40, di 60 caratteri l'una.",
    "entry_too_long": "La voce è troppo lunga: dividila in più voci collegate.",
    "nothing_changed": "Nessun cambiamento da salvare.",
    "entry_exists": "C'è già una ricetta con questo titolo: cambialo.",
    "recipe_changed": "Qualcuno ha cambiato questa ricetta nel frattempo: riaprila e rifai le modifiche.",
    "already_undone": "Questa modifica è già stata annullata.",
    "changed_since": "Non si può annullare: {what} è stata modificata di nuovo dopo. Annulla prima la modifica più recente, "
                     "oppure chiedi in chat di correggerla.",
    "added_since": "Alla voce «{title}» è stato aggiunto altro dopo: {what}. Annulla prima quello.",
    "events": "eventi", "links": "collegamenti", "due_dates": "scadenze", "attachments": "allegati",
    "the_entry": "la voce «{title}»", "the_due_date": "la scadenza «{title}»",
    "photo_not_image": "La foto di una ricetta deve essere un'immagine.",
    "proposal_outdated": "Nel frattempo qualcosa è cambiato: questa proposta non vale più.",
    "proposal_applied": "Questa proposta è già stata applicata.",
    "proposal_ignored": "Questa proposta è già stata ignorata.",
    "new_entry": "Nuova voce «{title}»",
    "with_event": ", evento del {date}",
    "with_due_date": ", scadenza il {date}",
    "changed_entry": "Modificata la voce «{title}»",
    "archived_entry": "Archiviata la voce «{title}»",
    "event_recorded": "{date}, «{title}»: {text}",
    "due_date_set": "Scadenza «{title}» il {date}",
    "due_date_completed": "Scadenza «{title}» completata",
    "due_date_cancelled": "Scadenza «{title}» annullata",
    "linked": "Collegata la voce «{title}» a {other}",
    "recipe_missing": "Ricetta incompleta, non salvata. Manca: {what}.",
    "missing_title": "il titolo", "missing_ingredients": "gli ingredienti", "missing_steps": "i passaggi",
    "servings": "Dosi", "prep": "Preparazione", "cook": "Cottura", "total": "Totale", "category": "Categoria",
    "cuisine": "Cucina", "diet": "Dieta", "ingredients": "Ingredienti", "steps": "Passaggi", "tools": "Attrezzi",
    "nutrition": "Valori", "notes": "Note", "source": "Fonte", "earlier_text": "Dal testo di prima:",
    "and": "e",
}

KEYWORDS = {
    "search_archive": "ricetta cucinare ingredienti dove sta trovare messo chi contatto telefono numero idraulico elettricista medico "
              "garanzia manuale istruzioni come si fa ripara guasto rotto non funziona errore ricordi sapere documenti animale "
              "taglia misura colore marca modello comprato",
    "read_entry": "dettagli completo tutto leggere aprire voce scheda",
    "save_entry": "ricorda ricordati segna segnati annota memorizza salva scrivi nuovo comprato ho abbiamo si chiama",
    "save_recipe": "ricetta tenere conserva salva link pagina sito piatto cucinare",
    "update_entry": "correggi cambia modifica aggiungi non è più adesso invece sbagliato aggiorna archivia risolto",
    "record_event": "fatto cambiato pulito riparato sostituito pagato venuto tecnico oggi ieri lavoro intervento",
    "set_due_date": "ricordami promemoria avvisami scadenza rinnovo assicurazione revisione tagliando fra mesi ogni anno entro "
                    "quando rifare",
    "list_due_dates": "scadenze cosa devo fare prossimi impegni in scadenza rinnovare arretrati settimana mese",
    "link_entry": "collega associa appartiene riguarda sensore dispositivo parte di",
    "archive_history": "chi ha cambiato modificato prima versione precedente vecchia storia annullato",
    "read_attachment": "documento foto file pdf allegato scansione fattura scontrino contratto manuale immagine",
    "find_entities": "accendi spegni apri chiudi cancello lampioni garage colonnina robot termostato temperatura gradi caldo "
                     "freddo umidità accesa spenta acceso spento luce lampada stato adesso sensore presa batteria allarme "
                     "finestra porta aperta chiusa stanza camera soggiorno cucina bagno consuma elettrodomestico frigorifero "
                     "lavatrice",
    "read_entities": "stato adesso valore attuale sensore attributi",
    "entity_history": "quante ore volte quando ultima volta è stata accesa acceso rimasta aperta aperto chiusa porta finestra "
                      "stufa caldaia luce presenza massima minima ieri settimana",
    "statistics": "andamento grafico confronto media massimo minimo consumo consumato mese scorso anno lavatrice "
                  "elettrodomestico temperatura mensile giornaliero",
    "energy": "corrente luce elettricità bolletta speso spesa costa costo quanto consumo consumiamo metano gas kwh euro solare "
              "pannelli fotovoltaico prodotto produzione immesso rete batteria oggi ieri mese anno acqua",
    "control_home": "accendi accendere accendimi spegni spegnere spegnimi apri aprire aprimi chiudi chiudere alza abbassa "
                    "imposta metti regola ferma avvia fai partire attiva disattiva blocca sblocca luce luci lampioni cancello "
                    "garage basculante porta serratura presa colonnina ricarica auto termostato riscaldamento stufa gradi "
                    "volume musica televisione robot aspirapolvere ventilatore scena tapparelle",
    "run_confirmed": "sì confermo procedi conferma",
    "camera_events": "chi è passato venuto arrivato uscito entrato cancello corriere pacco postino persona auto macchina targa "
                     "ladro notte ieri video registrazione giardino strada movimento ora",
    "camera_look": "guarda vedi vede mostra fammi vedere adesso c'è qualcuno foto immagine video colore com'è vestito giardino "
                   "cancello",
    "camera_status": "telecamera funziona spenta registra quali telecamere videosorveglianza",
}

ITALIAN = Language(
    code="it", name="Italian", phrases=PHRASES, date_format="%d/%m/%Y",
    empty_words=frozenset(
        "a ad al allo alla ai agli alle all c ce che chi ci cio col come con cosa cui da dal dallo dalla dai dagli dalle dall "
        "degli dei del della delle dello dell di dove e ed era fa fatto gli ha hai hanno ho i il in io l la le li lo ma mi mia "
        "mie mio ne negli nei nel nella nelle nello nell noi non nostra nostro o per perche piu quale quali quando quanto "
        "quante quanta quanti quella quello questa questo qui se sei si sia sono su sua sue sugli sui sul sulla sulle sullo "
        "sull suo ti tra tu un una uno va vi volta dell dov com".split()),
    ending=re.compile(r"(?<=\w{3})(?:h[ei]|i[aeo]|[aeiou])$"),
    keywords=KEYWORDS,
    mentions_attachment=re.compile(
        r"\b(?:foto|immagin|allegat|document|file|pdf|scansion|fattur|scontrin|ricevut|contratt|manual|etichett|targhett|ricetta"
        r"|ricord|memorizz|salva|segna|annota|registra)", re.I),
    asks_undo=re.compile(r"annull|cancell|elimin|togli|torna indietro|come prima|sbagliat", re.I),
    abbreviation=re.compile(
        r"(?<![^\W_])(?:es|ecc|sig|sigg|sig\.ra|dott|dr|ing|arch|geom|avv|prof|n|nr|pag|art|tel|ca|fig|vs|min|max)\. $",
        re.IGNORECASE),
    units={
        "€": ("euro", "euro"), "$": ("dollaro", "dollari"), "£": ("sterlina", "sterline"), "%": ("per cento", "per cento"),
        "°C": ("grado", "gradi"), "℃": ("grado", "gradi"), "°F": ("grado Fahrenheit", "gradi Fahrenheit"),
        "°": ("grado", "gradi"), "kWh": ("chilowattora", "chilowattora"), "Wh": ("wattora", "wattora"),
        "kW": ("chilowatt", "chilowatt"), "W": ("watt", "watt"), "m²": ("metro quadro", "metri quadri"),
        "m³": ("metro cubo", "metri cubi"), "mq": ("metro quadro", "metri quadri"), "mc": ("metro cubo", "metri cubi"),
        "km/h": ("chilometro orario", "chilometri orari"), "km": ("chilometro", "chilometri"), "m": ("metro", "metri"),
        "cm": ("centimetro", "centimetri"), "mm": ("millimetro", "millimetri"), "kg": ("chilo", "chili"),
        "g": ("grammo", "grammi"), "l": ("litro", "litri"), "ml": ("millilitro", "millilitri"), "min": ("minuto", "minuti"),
    },
    per={"kWh": "al chilowattora", "m³": "al metro cubo", "mc": "al metro cubo", "m²": "al metro quadro",
         "mq": "al metro quadro", "kg": "al chilo", "km": "al chilometro", "l": "al litro", "h": "all'ora", "ora": "all'ora",
         "giorno": "al giorno", "settimana": "a settimana", "mese": "al mese", "anno": "all'anno"},
    number=r"(?<![\d.,])(\d{1,3}(?:\.\d{3})+(?:,\d+)?|\d+(?:[.,]\d+)?)",
    spoken={"times": " per ", "about": "circa "},
    diets={"vegan": "vegana", "vegetarian": "vegetariana", "glutenfree": "senza glutine", "lowlactose": "poco lattosio",
           "lowcalorie": "poche calorie", "lowfat": "pochi grassi", "lowsalt": "poco sale", "diabetic": "per diabetici",
           "halal": "halal", "kosher": "kosher", "hindu": "indù"},
    nutrients={"calories": "calorie", "servingsize": "porzione", "carbohydratecontent": "carboidrati",
               "sugarcontent": "zuccheri", "proteincontent": "proteine", "fatcontent": "grassi",
               "saturatedfatcontent": "grassi saturi", "unsaturatedfatcontent": "grassi insaturi",
               "transfatcontent": "grassi trans", "fibercontent": "fibre", "sodiumcontent": "sodio",
               "cholesterolcontent": "colesterolo"},
    duration={"hour": ("ora", "ore"), "minute": ("minuto", "minuti")},
)
