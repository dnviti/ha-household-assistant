"""English."""

import re

from . import Language

PHRASES = {
    # What goes wrong while answering. Never the provider nor the model: that is in the log.
    "needs_admin": "The assistant needs attention from whoever manages Home Assistant.",
    "cannot_answer": "I can't answer right now. Try again shortly.",
    "took_too_long": "It took me too long and I stopped. Try again shortly.",
    "agent_interrupted": "The assistant closed unexpectedly. I restarted it: try again.",
    "configuration_missing": "The assistant is not ready yet. Try again shortly.",
    "spending_limit": "We have reached this month's spending limit: the chat starts again next month, or when the limit is "
                      "raised.",
    "interrupted": "Answer stopped.",
    "too_many_requests": "Too many requests in a short time: try again in a few minutes.",
    "refused_message": "I can't answer this message.",
    "no_answer": "No answer came to me. Try again.",
    "refused_recording": "I can't transcribe this recording.",
    "refused_reading": "I can't read this answer.",
    "command_running": "The command was sent, but I don't know yet how it ended.",
    "command_unknown": "I don't know whether the command arrived: check before repeating it.",
    # Requests
    "wrong_token": "Access denied.",
    "internal_error": "Internal error of the server.",
    "bad_request": "Request not valid.",
    "user_missing": "The user is missing.",
    "does_not_exist": "it does not exist.",
    "entry": "Entry", "recipe": "Recipe", "operation": "Change", "attachment": "Attachment", "photo": "Photo",
    "file": "File", "message": "Message", "proposal": "Proposal", "media": "Picture or clip", "event": "Event",
    "due_date": "Due date", "version": "Version", "request": "Request", "recent_change": "A recent change to undo",
    "database_unavailable": "The household archive does not answer. Try again shortly.",
    "conflict": "Someone else is writing the same thing. Try again.",
    "conversation_gone": "This conversation no longer exists: it was deleted. Open a new one.",
    "conversation_busy": "I'm still answering the previous message.",
    "delete_busy": "An answer is still arriving: wait until it ends, or stop it, then delete.",
    "busy": "I'm already answering others. Try again in a moment.",
    "message_too_long": "The message can have at most {limit} characters.",
    "message_empty": "The message is empty.",
    "too_many_attachments": "At most {limit} files can be attached.",
    "images_too_heavy": "The images are too heavy: send fewer at a time.",
    "image_too_heavy": "The image “{name}” is over 12 MB: make it smaller before sending it in the chat.",
    "file_too_large": "The file is over 25 MB.",
    "file_empty": "The file is empty.",
    "file_not_allowed": "You can upload JPEG, PNG, WebP and GIF images, PDFs and text files. HEIC photos must be converted to "
                        "JPEG first.",
    "pdf_protected": "The PDF is protected by a password and cannot be read: upload a copy without password.",
    "pdf_unreadable": "The PDF does not open: the file seems damaged. Upload it again, or send photos of the pages.",
    "scan_busy": "Another scan is already being opened: try again shortly.",
    "recording_too_large": "The recording is over 8 MB.",
    "recording_too_long": "The recording is longer than 3 minutes: dictate one piece at a time.",
    "recording_format": "The recording must be a 16 bit PCM WAV, mono, 16 kHz.",
    "nothing_to_read": "There is nothing to read in this answer.",
    "voice_missing": "There is no reading voice for {language} yet. A Mistral voice can be chosen in the options of the "
                     "assistant.",
    "clip_too_large": "The clip is too large.",
    "media_expired": "Frigate has already deleted this recording, or never made it.",
    "cameras_unavailable": "Frigate does not answer: the cameras cannot be consulted now.",
    # Archive
    "secret_refused": "It seems to contain a password, a PIN, a code or a card number: it is not saved. Keep it in a password "
                      "manager.",
    "title_empty": "The title is empty.",
    "title_too_long": "The title is missing or too long.",
    "keywords_limit": "There can be at most 40 keywords, of 60 characters each.",
    "entry_too_long": "The entry is too long: split it into several linked entries.",
    "nothing_changed": "There is nothing to change.",
    "entry_exists": "There is already a recipe with this title: change it.",
    "recipe_changed": "Someone changed this recipe in the meantime: open it again and redo your changes.",
    "already_undone": "This change was already undone.",
    "changed_since": "It cannot be undone: {what} was changed again later. Undo the most recent change first, or ask in the chat "
                     "to correct it.",
    "added_since": "Something was added to the entry “{title}” later: {what}. Undo that first.",
    "events": "events", "links": "links", "due_dates": "due dates", "attachments": "attachments",
    "the_entry": "the entry “{title}”", "the_due_date": "the due date “{title}”",
    "photo_not_image": "The photo of a recipe must be an image.",
    "proposal_outdated": "Something changed in the meantime: this proposal is no longer valid.",
    "proposal_applied": "This proposal was already applied.",
    "proposal_ignored": "This proposal was already ignored.",
    # Summaries of what was saved
    "new_entry": "New entry “{title}”",
    "with_event": ", event of {date}",
    "with_due_date": ", due on {date}",
    "changed_entry": "Changed the entry “{title}”",
    "archived_entry": "Archived the entry “{title}”",
    "event_recorded": "{date}, “{title}”: {text}",
    "due_date_set": "Due date “{title}” on {date}",
    "due_date_completed": "Due date “{title}” completed",
    "due_date_cancelled": "Due date “{title}” cancelled",
    "linked": "Linked the entry “{title}” to {other}",
    # Recipes
    "recipe_missing": "Incomplete recipe, not saved. Missing: {what}.",
    "missing_title": "the title", "missing_ingredients": "the ingredients", "missing_steps": "the steps",
    "servings": "Servings", "prep": "Preparation", "cook": "Cooking", "total": "Total", "category": "Category",
    "cuisine": "Cuisine", "diet": "Diet", "ingredients": "Ingredients", "steps": "Steps", "tools": "Tools",
    "nutrition": "Nutrition", "notes": "Notes", "source": "Source", "earlier_text": "From the earlier text:",
    "and": "and",
}

KEYWORDS = {
    "search_archive": "recipe cook ingredients where find put who contact phone number plumber electrician doctor warranty manual "
              "instructions how to repair fault broken not working error remember know documents pet size measure colour brand "
              "model bought",
    "read_entry": "details complete everything read open entry card",
    "save_entry": "remember note write down memorize save new bought have is called",
    "save_recipe": "recipe keep save link page site dish cook",
    "update_entry": "correct change edit add no longer now instead wrong update archive solved",
    "record_event": "done changed cleaned repaired replaced paid came technician today yesterday work job",
    "set_due_date": "remind reminder notify deadline renewal insurance inspection service months every year by when redo",
    "list_due_dates": "due dates deadlines what must do next expiring renew overdue week month",
    "link_entry": "link connect belongs about sensor device part of",
    "archive_history": "who changed edited before previous version old history undone",
    "read_attachment": "document photo file pdf attachment scan invoice receipt contract manual picture",
    "find_entities": "turn on off open close gate lights garage charger robot thermostat temperature degrees hot cold humidity "
                     "state now sensor socket battery alarm window door room bedroom living kitchen bathroom uses appliance "
                     "fridge washing machine",
    "read_entities": "state now value current sensor attributes",
    "entity_history": "how many hours times when last time was on open closed door window stove boiler light presence maximum "
                      "minimum yesterday week",
    "statistics": "trend chart comparison average maximum minimum consumption used last month year washing machine appliance "
                  "temperature monthly daily",
    "energy": "power electricity light bill spent spend cost how much consumption use gas kwh euro dollars solar panels "
              "photovoltaic produced production exported grid battery today yesterday month year water",
    "control_home": "turn on switch off open close raise lower set put adjust stop start run activate deactivate lock unlock "
                    "light lights gate garage door socket charging car thermostat heating degrees volume music television "
                    "robot vacuum fan scene shutters blinds",
    "run_confirmed": "yes confirm go ahead proceed",
    "camera_events": "who passed came arrived left entered gate courier parcel postman person car plate thief night yesterday "
                     "video recording garden street movement time",
    "camera_look": "look see show now is there someone photo picture video colour wearing garden gate",
    "camera_status": "camera works off records which cameras surveillance",
}

ENGLISH = Language(
    code="en", name="English", phrases=PHRASES, date_format="%-d %B %Y",
    empty_words=frozenset(
        "a an and are as at be been but by can could did do does for from had has have he her his how i if in is it its me my "
        "of on or our she so than that the their them then there these they this those to us was we were what when where "
        "which who why will with would you your com".split()),
    ending=re.compile(r"(?<=\w{3})(?:ies|ing|ed|es|e|s|y)$"),
    keywords=KEYWORDS,
    mentions_attachment=re.compile(
        r"\b(?:photo|picture|image|attach|document|file|pdf|scan|invoice|receipt|contract|manual|label|recipe|remember|memori[sz]"
        r"|save|note|record|store|keep)", re.I),
    asks_undo=re.compile(r"undo|delete|remove|cancel|go back|as before|wrong|revert", re.I),
    abbreviation=re.compile(r"(?<![^\W_])(?:e\.g|i\.e|etc|mr|mrs|ms|dr|prof|st|no|nr|art|tel|ca|approx|fig|vs|min|max|pag)\. $",
                            re.IGNORECASE),
    units={
        "€": ("euro", "euros"), "$": ("dollar", "dollars"), "£": ("pound", "pounds"), "%": ("percent", "percent"),
        "°C": ("degree", "degrees"), "℃": ("degree", "degrees"), "°F": ("degree Fahrenheit", "degrees Fahrenheit"),
        "°": ("degree", "degrees"), "kWh": ("kilowatt hour", "kilowatt hours"), "Wh": ("watt hour", "watt hours"),
        "kW": ("kilowatt", "kilowatts"), "W": ("watt", "watts"), "m²": ("square metre", "square metres"),
        "m³": ("cubic metre", "cubic metres"), "km/h": ("kilometre per hour", "kilometres per hour"),
        "mph": ("mile per hour", "miles per hour"), "km": ("kilometre", "kilometres"), "m": ("metre", "metres"),
        "cm": ("centimetre", "centimetres"), "mm": ("millimetre", "millimetres"), "kg": ("kilo", "kilos"),
        "g": ("gram", "grams"), "l": ("litre", "litres"), "ml": ("millilitre", "millilitres"), "min": ("minute", "minutes"),
        "oz": ("ounce", "ounces"), "lb": ("pound", "pounds"), "ft": ("foot", "feet"),
    },
    per={"kWh": "per kilowatt hour", "m³": "per cubic metre", "m²": "per square metre", "kg": "per kilo", "km": "per kilometre",
         "l": "per litre", "h": "per hour", "hour": "per hour", "day": "a day", "week": "a week", "month": "a month",
         "year": "a year"},
    number=r"(?<![\d.,])(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)",
    spoken={"times": " by ", "about": "about "},
    diets={"vegan": "vegan", "vegetarian": "vegetarian", "glutenfree": "gluten free", "lowlactose": "low lactose",
           "lowcalorie": "low calorie", "lowfat": "low fat", "lowsalt": "low salt", "diabetic": "for diabetics",
           "halal": "halal", "kosher": "kosher", "hindu": "Hindu"},
    nutrients={"calories": "calories", "servingsize": "serving", "carbohydratecontent": "carbohydrates",
               "sugarcontent": "sugar", "proteincontent": "protein", "fatcontent": "fat",
               "saturatedfatcontent": "saturated fat", "unsaturatedfatcontent": "unsaturated fat",
               "transfatcontent": "trans fat", "fibercontent": "fibre", "sodiumcontent": "sodium",
               "cholesterolcontent": "cholesterol"},
    duration={"hour": ("hour", "hours"), "minute": ("minute", "minutes")},
)
