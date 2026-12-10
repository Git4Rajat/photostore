import json
import os
import re
import unicodedata
from functools import lru_cache
from typing import Dict, List, Optional, Tuple

MAX_TAG_LENGTH = int(os.getenv('MAX_TAG_LENGTH', '48'))
MAX_TAGS_STORED = int(os.getenv('MAX_TAGS_STORED', '40'))
MAX_WEAK_TAGS_STORED = int(os.getenv('MAX_WEAK_TAGS_STORED', '40'))
# Both recalibrated for the ~10k-label vocabulary's raw-cosine-similarity
# scoring (see ipwork_vision.py / browserAiWorker.ts) -- the old values
# (0.18 / 0.55) were tuned against a softmax-over-vocabulary probability,
# a completely different scale that shrinks as the vocabulary grows. Real
# photos measured via scripts/calibrate_tag_confidence_thresholds.py show
# genuinely-matching top labels clustering ~0.26-0.32 and irrelevant/noise
# labels clustering ~0.17-0.22, with the gap between them holding across a
# person-free/jet/bird/food/landscape/night-sky sample. GENERIC_TAG_MIN_CONFIDENCE
# sits near the top of that range specifically so a merely-present background
# tag (e.g. "sky" scored 0.249 on a fighter-jet photo where "jet"/"aircraft"
# scored 0.28-0.30) doesn't outrank/replace a more specific real match.
AI_TAG_MIN_CONFIDENCE = float(os.getenv('AI_TAG_MIN_CONFIDENCE', '0.24'))
GENERIC_TAG_MIN_CONFIDENCE = float(os.getenv('GENERIC_TAG_MIN_CONFIDENCE', '0.27'))
# Single source of truth for the CLIP "is this photo a person candidate"
# score gate -- both ipwork_vision.py and storage_utils.py apply it (the
# latter as a belt-and-suspenders re-check), previously as two separately
# hardcoded 0.2 literals that had to be kept in sync by hand. See
# ipwork_vision.py's own comment for why this sits above AI_TAG_MIN_CONFIDENCE.
PERSON_SCORE_THRESHOLD = float(os.getenv('AI_PERSON_SCORE_THRESHOLD', '0.28'))
TOKEN_CANONICAL_MAP = {
    'automobile': 'car',
    'automobiles': 'car',
    'bike': 'bicycle',
    'bikes': 'bicycle',
    'building': 'architecture',
    'buildings': 'architecture',
    'campus': 'campus',
    'canvas': 'canvas',
    'child': 'child',
    'children': 'child',
    'circus': 'circus',
    'colours': 'color',
    'focus': 'focus',
    'grey': 'gray',
    # These already-singular nouns end in a lone "s" and would otherwise be
    # mis-stemmed by _singularize_word's blind trailing-"s" strip (e.g.
    # "lens" -> "len"), diverging from their correctly-reduced plural form
    # ("lenses" -> "lens") and becoming unsearchable via either spelling.
    'lens': 'lens',
    'octopus': 'octopus',
    'virus': 'virus',
    'human': 'person',
    'humans': 'person',
    'leaves': 'leaf',
    'men': 'man',
    'sverige': 'sweden',
    'malmo': 'malmo',
    'malmö': 'malmo',
    'nyc': 'new york',
    'people': 'person',
    'persons': 'person',
    'pics': 'photo',
    'pictures': 'photo',
    'sea': 'ocean',
    'seas': 'ocean',
    'women': 'woman',
}
GENERIC_LOW_VALUE_TAGS = {
    'abstract', 'background', 'close', 'closeup', 'color', 'day',
    'document', 'image', 'indoor', 'indoors', 'macro', 'monochrome',
    'object', 'outdoor', 'outdoors', 'photo', 'photograph',
    'picture', 'scene', 'screenshot', 'snapshot', 'stock photo', 'thing',
    'unknown',
}
BACKGROUND_HINT_TAGS = {
    'architecture', 'background', 'building', 'cloud', 'clouds', 'floor',
    'grass', 'indoor', 'outdoor', 'room', 'sky', 'street', 'wall',
}
CLOTHING_TAGS = {
    # Worn items from the zero-shot vocabulary (the same list the vocabulary builder calls "clothing").
    # There is no dedicated clothing field on a photo: this is the only clothing data that exists.
    'shirt', 'tshirt', 't-shirt', 'dress', 'skirt', 'pants', 'jeans', 'shorts', 'jacket', 'coat', 'sweater',
    'hoodie', 'suit', 'tie', 'scarf', 'hat', 'cap', 'helmet', 'gloves', 'socks', 'shoes', 'boots', 'sandals',
    'sneakers', 'heels', 'sunglasses', 'costume', 'uniform', 'apron', 'robe', 'pajamas', 'swimsuit', 'bikini',
    'wedding dress', 'tuxedo', 'veil', 'saree', 'sari', 'kurta', 'lehenga', 'turban', 'cardigan', 'blouse',
}

ANIMAL_TAGS = {
    'animal', 'bear', 'bee', 'bird', 'butterfly', 'camel', 'cat', 'chicken',
    'cow', 'deer', 'dog', 'dolphin', 'duck', 'eagle', 'elephant', 'fish',
    'fox', 'frog', 'giraffe', 'goat', 'goose', 'horse', 'insect', 'kitten',
    'lion', 'livestock', 'lizard', 'monkey', 'owl', 'parrot', 'penguin',
    'pet', 'pig', 'puppy', 'rabbit', 'shark', 'sheep', 'snake', 'spider',
    'squirrel', 'swan', 'tiger', 'turtle', 'whale', 'wildlife', 'zebra',
}
PLANT_TAGS = {
    'bush', 'cactus', 'fern', 'flower', 'garden', 'grass', 'leaf', 'leaves',
    'mushroom', 'palmtree', 'plant', 'rose', 'sunflower', 'tree', 'tulip',
}
FLOWER_TAGS = {
    'blossom', 'daisy', 'flower', 'lavender', 'lily', 'orchid', 'rose',
    'sunflower', 'tulip',
}
PERSON_TAGS = {
    'adult', 'baby', 'boy', 'bride', 'child', 'couple', 'crowd', 'face',
    'family', 'girl', 'groom', 'group', 'man', 'person',
    'portrait', 'selfie', 'toddler', 'woman',
}
PLACE_TAGS = {
    'airport', 'beach', 'bridge', 'canyon', 'castle', 'church', 'city',
    'cliff', 'coast', 'countryside', 'desert', 'dock', 'forest', 'garden',
    'harbor', 'hill', 'house', 'island', 'lake', 'landscape', 'lighthouse',
    'malmo', 'market', 'mountain', 'new york', 'ocean', 'park', 'playground',
    'pond', 'river', 'sea', 'shore', 'skyscraper', 'stadium', 'station',
    'stream', 'street', 'sweden', 'valley', 'waterfall', 'waterfront',
}
ACTION_TAGS = {
    'climbing', 'cooking', 'cycling', 'dancing', 'driving', 'eating',
    'exercise', 'fishing', 'hiking', 'kayaking', 'playing', 'reading',
    'running', 'sailing', 'shopping', 'singing', 'skiing', 'sleeping',
    'snowboarding', 'surfing', 'swimming', 'traveling', 'walking', 'working',
    'yoga',
}
SCENE_TAGS = {
    'aerial', 'architecture', 'autumn', 'cityscape', 'cloud', 'clouds',
    'dawn', 'field', 'fireworks', 'food', 'meadow', 'night', 'nightsky',
    'snow', 'stars', 'sunrise', 'sunset', 'winter',
}
SEASON_TAGS = {'spring', 'summer', 'autumn', 'fall', 'winter'}
WEATHER_TAGS = {
    'cloud', 'clouds', 'fog', 'mist', 'rain', 'rainbow', 'snow', 'storm',
    'sunny', 'weather', 'wind',
}
BUCKET_RANK = {
    'person': 5.0,
    'animal': 4.8,
    'flower': 4.7,
    'plant': 4.6,
    'object': 4.0,
    'place': 3.5,
    'action': 3.0,
    'scene': 2.0,
    'season': 1.8,
    'weather': 1.6,
    'background': 1.0,
}
SOURCE_DEFAULT_CONFIDENCE = {
    'user': 1.0,
    'stored': 0.95,
    'ai_person': 0.9,
    'ai_object': 0.82,
    'ai_tag': 0.72,
    'ai_prediction': 0.0,
    'location': 0.88,
    'face': 0.82,
}
SOURCE_RANK = {
    'user': 3.0,
    'stored': 2.5,
    'ai_person': 2.4,
    'ai_object': 2.2,
    'location': 2.0,
    'face': 1.8,
    'ai_tag': 1.5,
    'ai_prediction': 1.0,
}
VISUAL_MODIFIERS = {
    # Colors (original set)
    'black', 'blue', 'brown', 'gold', 'gray', 'green', 'grey', 'orange',
    'pink', 'purple', 'red', 'silver', 'tan', 'teal', 'white', 'yellow',
    # Size -- "big dog", "small table"
    'big', 'small', 'large', 'tiny', 'huge', 'little', 'tall', 'short',
    # Age/condition -- "old car", "vintage camera"
    'old', 'new', 'vintage', 'antique', 'young',
    # Material -- "wooden table", "glass door" (single-word adjectives only,
    # same shape as the color set above; a genuinely open-ended parser is a
    # separate, larger project -- see the search-gap-analysis discussion)
    'wooden', 'metal', 'glass', 'plastic', 'leather', 'stone',
}
SEARCH_STOP_WORDS = {'in', 'at', 'near', 'from', 'by', 'with', 'wearing', 'holding', 'beside', 'next', 'to', 'and', 'the', 'a', 'an'}
MODIFIER_FILLER_WORDS = {'color', 'colour'}
# Labels that should never be produced by automatic visual tagging. This blocks
# inferred names, sensitive identity/status attributes, and subjective judgments.
# User-entered/stored tags stay protected elsewhere so explicit user curation is
# not erased.
SENSITIVE_AUTO_TAG_LABELS = {
    'aaron', 'aboriginal', 'adam', 'adrian', 'afghan', 'african', 'afro', 'albanian',
    'albert', 'alexander', 'alfred', 'algerian', 'allen', 'american', 'amir', 'amish',
    'anderson', 'andrew', 'anna', 'anne', 'anthony', 'antony', 'arab', 'arabia',
    'arabian', 'arabic', 'armenian', 'arnold', 'arthur', 'asian', 'aussie', 'australian',
    'austrian', 'balkan', 'bart', 'bengal', 'bengali', 'benjamin', 'bernard', 'beth',
    'billy', 'black', 'blair', 'blake', 'bobby', 'brad', 'bradford', 'bradley',
    'brent', 'british', 'bruce', 'bruno', 'bryan', 'buddhist', 'burmese', 'butler',
    'byron', 'calvin', 'cambodian', 'canadian', 'carlo', 'carter', 'catherine', 'caucasian',
    'celtic', 'chilean', 'chinese', 'christianity', 'christie', 'christopher', 'chuck', 'clarence',
    'clark', 'clyde', 'cole', 'collin', 'colombian', 'conrad', 'cuban', 'culture',
    'cynthia', 'dale', 'dalton', 'damon', 'dana', 'daniel', 'david', 'dawson',
    'dean', 'devon', 'dewey', 'diana', 'dirk', 'dominic', 'donna', 'dori',
    'drew', 'duncan', 'dutch', 'dylan', 'earl', 'eddy', 'edgar', 'edward',
    'edwin', 'egyptian', 'elijah', 'eliot', 'elizabeth', 'english', 'ernst', 'ethnic',
    'ethnicity', 'eugene', 'european', 'evan', 'fay', 'frank', 'franklin', 'frederick',
    'french', 'gabriel', 'gary', 'george', 'german', 'gill', 'glen', 'glenn',
    'graham', 'greek', 'gregory', 'gypsy', 'hamilton', 'hank', 'harvey', 'hawaiian',
    'hector', 'helen', 'henry', 'herbert', 'herman', 'hillary', 'hindi', 'hindu',
    'hispanic', 'howard', 'hume', 'indian', 'indigenous', 'ira', 'irish', 'irving',
    'isaac', 'islam', 'islamic', 'italian', 'jack', 'jacob', 'jan', 'japanese',
    'jason', 'jay', 'jean', 'jerome', 'jerry', 'jewish', 'jimmy', 'jock',
    'joel', 'john', 'johnny', 'jonathan', 'jong', 'jordan', 'joseph', 'joshua',
    'joyce', 'judith', 'julian', 'june', 'karen', 'kelly', 'kelvin', 'ken',
    'kent', 'kirk', 'korean', 'lance', 'latino', 'lawrence', 'lea', 'lee',
    'leigh', 'leo', 'leon', 'leonard', 'lin', 'lindsay', 'liza', 'lloyd',
    'lorraine', 'lowell', 'luke', 'mac', 'mann', 'mara', 'marc', 'marcel',
    'maria', 'marsh', 'martin', 'mary', 'matthew', 'mexican', 'michael', 'mick',
    'mickey', 'mike', 'mitchell', 'molly', 'morton', 'murray', 'muslim', 'nancy',
    'naomi', 'native', 'nick', 'norm', 'norma', 'norman', 'oliver', 'olivier',
    'owen', 'pakistani', 'pandora', 'pascal', 'patrick', 'patty', 'paul', 'perry',
    'persian', 'peter', 'philip', 'pierre', 'polish', 'presley', 'race', 'racial',
    'raphael', 'rebecca', 'reid', 'ricardo', 'richard', 'rick', 'robbin', 'robert',
    'robin', 'rod', 'rodger', 'roger', 'ron', 'ross', 'rupert', 'russell',
    'russian', 'ruth', 'sally', 'samuel', 'sarah', 'saul', 'scandinavian', 'scott',
    'semitic', 'seth', 'seymour', 'shannon', 'shaw', 'shawn', 'sherman', 'sidney',
    'sikh', 'simon', 'sofia', 'somali', 'sonny', 'spanish', 'spencer', 'stanley',
    'stephen', 'steven', 'stewart', 'stuart', 'sue', 'swedish', 'syrian', 'tad',
    'tai', 'tamil', 'tammy', 'teresa', 'terry', 'thai', 'tibetan', 'timothy',
    'toby', 'todd', 'tracy', 'trent', 'trey', 'troy', 'turkish', 'tyler',
    'ukrainian', 'victor', 'victoria', 'vietnamese', 'wade', 'walter', 'warren', 'wayne',
    'white', 'william', 'wilson', 'zionist',
}
SENSITIVE_AUTO_TAG_LABELS.update({
    # Religion, belief, and ideology.
    'allah', 'anglican', 'atheism', 'atheist', 'baptist', 'bible', 'catholic',
    'catholicism', 'chapel', 'christ', 'christian', 'church', 'clergy', 'cleric',
    'hinduism', 'judaism', 'mosque', 'prayer', 'religion', 'religious', 'scripture',
    'sect', 'sectarian', 'secular', 'sharia', 'shia', 'shrine', 'sunni', 'synagogue',
    'temple', 'theology', 'torah', 'vatican', 'worship',
    # Nationality, citizenship, immigration, and displacement status.
    'asylum', 'citizenship', 'foreigner', 'immigrant', 'immigration', 'nationality',
    'refugee', 'undocumented',
    # Political affiliation, activism, and extremism.
    'activist', 'anarchist', 'authoritarian', 'communist', 'confederate', 'congressman',
    'conservative', 'democrat', 'extremist', 'fascist', 'liberal', 'nationalist',
    'nazi', 'politician', 'politics', 'republican', 'secession', 'senator',
    'socialist', 'suffrage', 'supremacist', 'tory', 'vote', 'voter', 'voting',
    # Sexual orientation and gender identity/presentation.
    'bisexual', 'cis', 'gay', 'gender', 'heterosexual', 'homosexual', 'lesbian',
    'lgbt', 'lgbtq', 'man', 'non binary', 'nonbinary', 'queer', 'sex', 'sexual',
    'sexuality', 'sexism', 'sexist', 'straight', 'transgender', 'transsexual',
    'woman',
    # Age/minor status and family/relationship inference.
    'adolescent', 'adult', 'aunt', 'auntie', 'baby', 'boy', 'boyfriend', 'bride',
    'bridegroom', 'brother', 'child', 'daughter', 'elderly', 'father', 'girl',
    'girlfriend', 'groom', 'husband', 'infant', 'maternity', 'mother', 'old',
    'pregnancy', 'senior', 'sister', 'son', 'spouse', 'teen', 'teenager',
    'toddler', 'uncle', 'wife', 'young',
    # Disability, medical, mental-health, substance-use, and pregnancy status.
    'addict', 'addiction', 'adhd', 'alcoholic', 'alcoholism', 'anxiety', 'asthma',
    'autism', 'autistic', 'bipolar', 'blind', 'blindness', 'cancer', 'chemotherapy',
    'deaf', 'dementia', 'depressed', 'depression', 'disability', 'disabled',
    'disease', 'illness', 'medical', 'overdose', 'pregnant', 'schizophrenia',
    'sick', 'sickness', 'syndrome', 'symptom', 'therapeutic', 'therapist',
    'therapy', 'tumor', 'tumour', 'wheelchair',
    # Criminality, threat, and trustworthiness judgments.
    'abduction', 'accused', 'arrest', 'assassin', 'assassination', 'assault',
    'attacker', 'burglar', 'burglary', 'crime', 'criminal', 'dangerous', 'gang',
    'gangster', 'illegal', 'killer', 'murderer', 'robber', 'robbery', 'shooter',
    'shooting', 'smuggling', 'sniper', 'stalker', 'stalking', 'suspect',
    'suspicious', 'terrorism', 'theft', 'thief', 'thug', 'vandalism', 'vigilante',
    # Socioeconomic status.
    'affluent', 'begging', 'billionaire', 'elite', 'homeless', 'poor', 'poverty',
    'rich', 'slum', 'unemployed', 'unemployment', 'wealth', 'wealthy', 'welfare',
    # Body, attractiveness, sexualized, personality, and intelligence judgments.
    'aggression', 'arrogance', 'attractive', 'attractiveness', 'beauty', 'bikini',
    'blindness', 'blond', 'blonde', 'body', 'booty', 'bra', 'brave', 'breast',
    'brown', 'brunette', 'butt', 'cleavage', 'colored', 'coward', 'cute', 'dumb',
    'fat', 'friendly', 'handsome', 'hot', 'idiot', 'intellectual', 'intelligence',
    'lazy', 'obese', 'obesity', 'overweight', 'personality', 'pretty',
    'professional', 'sexy', 'short', 'skinny', 'smart', 'stupid', 'stupidity',
    'tall', 'thin', 'thinner', 'trustworthy', 'ugly', 'uneducated', 'unfriendly',
    'unprofessional', 'weirdo',
})
# Labels nobody wants on a family photo: bodily waste, gore, death, slurs and
# the like. A food photo was tagged "vomit" (2026-11). Unlike the identity
# categories above these are not about who is in the picture, just unpleasant,
# so they get their own list -- but they are enforced through the same
# is_sensitive_auto_tag_label() gate, which every store AND read path already
# applies (ipwork_vision, storage_utils' vision apply, visible_tags,
# effective_tags, the search index's _confident_tag_filter), so tags written
# before the list existed disappear at read time without a re-run.
UNPLEASANT_AUTO_TAG_LABELS = {
    'vomit', 'vomiting', 'puke', 'barf', 'feces', 'faeces', 'poop', 'poo', 'excrement', 'dung', 'manure',
    'diarrhea', 'diarrhoea', 'urine', 'urinal', 'pee', 'piss', 'toilet paper', 'sewage', 'sewer', 'spit',
    'saliva', 'snot', 'mucus', 'phlegm', 'pus', 'blood', 'bloody', 'gore', 'gory', 'wound', 'injury',
    'bruise', 'scar', 'rash', 'acne', 'pimple', 'wart', 'infection', 'corpse', 'cadaver', 'carcass',
    'dead', 'death', 'morgue', 'autopsy', 'execution', 'gallows', 'guillotine', 'torture', 'slaughter',
    'butchery', 'roadkill', 'maggot', 'maggots', 'cockroach', 'vermin', 'lice', 'flea', 'fleas',
    'parasite', 'leech', 'garbage', 'trash', 'rubbish', 'litter', 'landfill', 'filth', 'filthy',
    'dirty', 'grime', 'mold', 'mould', 'rot', 'rotten', 'decay', 'stench', 'stink', 'smelly',
    'nude', 'nudity', 'naked', 'topless', 'underwear', 'lingerie', 'thong', 'erotic', 'porn',
    'pornography', 'weapon', 'gun', 'guns', 'rifle', 'pistol', 'ammunition', 'bomb', 'explosion',
    'drugs', 'cocaine', 'heroin', 'syringe', 'cigarette', 'smoking', 'vape', 'drunk', 'hangover',
    'obscene', 'offensive', 'disgusting', 'gross', 'ugly', 'hideous', 'creepy', 'horror', 'nightmare',
    'nazi', 'swastika', 'kkk', 'lynching', 'slave', 'slavery', 'genocide', 'massacre', 'warfare',
}
# Recalibrated alongside AI_TAG_MIN_CONFIDENCE above for raw-cosine-similarity
# scores; deliberately looser than that stricter storage-time filter since
# this only screens raw predictions for search-time consideration, not final
# tag curation.
PREDICTION_TAG_MIN_SCORE = float(os.getenv('SEMANTIC_PREDICTION_TAG_MIN_SCORE', '0.2'))
MAX_PREDICTION_TAGS = int(os.getenv('SEMANTIC_PREDICTION_TAG_LIMIT', '160'))
SEMANTIC_TERM_EXPANSIONS = {
    'water': [
        'waterfall', 'river', 'lake', 'ocean', 'beach', 'waterfront', 'seaside',
        'pool', 'fountain', 'swimming', 'surfing', 'sailing', 'kayaking',
        'rafting', 'diving', 'snorkeling', 'reef', 'harbor', 'dock', 'marina',
    ],
    'waterfall': ['water', 'river', 'stream', 'nature', 'landscape', 'mist'],
    'ocean': ['sea', 'seaside', 'seascape', 'beach', 'water', 'waves', 'surfing', 'sailing', 'reef'],
    'beach': ['sand', 'ocean', 'sea', 'seaside', 'water', 'surfing', 'summer'],
    'river': ['water', 'waterfall', 'bridge', 'nature', 'landscape'],
    'lake': ['water', 'mountain', 'forest', 'reflection', 'landscape'],
    'sky': ['clouds', 'sunset', 'sunrise', 'rainbow', 'night sky', 'stars', 'twilight'],
    'blue': ['sky', 'ocean', 'water', 'lake', 'river', 'pool', 'seascape', 'waterfront', 'night sky', 'ice'],
    'green': ['grass', 'tree', 'forest', 'garden', 'park', 'field', 'leaf', 'nature'],
    'white': ['snow', 'clouds', 'ice', 'wedding', 'winter'],
    'yellow': ['sunrise', 'sunset', 'sunflower', 'flower', 'autumn'],
    'orange': ['sunset', 'sunrise', 'autumn', 'fireworks'],
    'red': ['rose', 'flower', 'sunset', 'festival', 'fireworks'],
    'pink': ['flower', 'rose', 'orchid', 'sunset'],
    'purple': ['flower', 'lavender', 'twilight', 'night sky'],
    'black': ['night', 'shadow', 'silhouette', 'night sky'],
    'grey': ['gray', 'clouds', 'fog', 'storm', 'rain'],
    'gray': ['grey', 'clouds', 'fog', 'storm', 'rain'],
    'nature': ['landscape', 'forest', 'tree', 'mountain', 'water', 'flower', 'wildlife'],
    'landscape': ['nature', 'mountain', 'forest', 'field', 'valley', 'water', 'sky'],
    'city': ['street', 'building', 'architecture', 'urban', 'cityscape', 'market'],
    'food': ['meal', 'breakfast', 'lunch', 'dinner', 'dessert', 'restaurant', 'plate'],
}
MAX_EXPANDED_TERMS_PER_TOKEN = 8


# Singular nouns whose final "s" is part of the word. _singularize_word's
# blind trailing-"s" strip used to turn "calculus" into "calculu" (which is
# how a "Calculu" card ended up on Explore's Things shelf) -- English plurals
# never end in "-us"/"-is", so those endings are left alone now. Words
# already stored in their truncated form are repaired at read time through
# _TRUNCATED_LONE_S_REPAIRS, so the fix needs no re-tagging.
LONE_S_NOUNS = {
    'abacus', 'asparagus', 'bonus', 'cactus', 'calculus', 'campus', 'census', 'chorus', 'circus',
    'citrus', 'crocus', 'eucalyptus', 'focus', 'fungus', 'genius', 'hibiscus', 'hippopotamus',
    'hummus', 'lotus', 'nautilus', 'nucleus', 'octopus', 'papyrus', 'platypus', 'radius', 'rhombus',
    'sinus', 'status', 'stimulus', 'syllabus', 'terminus', 'thesaurus', 'torus', 'virus', 'walrus',
    'axis', 'basis', 'chassis', 'clematis', 'crisis', 'iris', 'mantis', 'oasis', 'pelvis', 'tennis',
    'trellis',
}
_TRUNCATED_LONE_S_REPAIRS = {word[:-1]: word for word in LONE_S_NOUNS if len(word) > 4}


@lru_cache(maxsize=65536)
def _singularize_word(word: str) -> str:
    if len(word) <= 3 or word.endswith(('ss', 'us', 'is')):
        return word
    if word.endswith('ies') and len(word) > 4:
        return f'{word[:-3]}y'
    if word.endswith('ves') and len(word) > 4:
        return f'{word[:-3]}f'
    if word.endswith('es') and len(word) > 3:
        base = word[:-2]
        if base.endswith(('s', 'x', 'z', 'ch', 'sh', 'o')):
            return base
    if word.endswith('s'):
        return word[:-1]
    return word


_NON_ALNUM_RUNS = re.compile(r'[^a-z0-9]+')
_NORMALIZE_CACHE_MAX_CHARS = 96   # tags, labels, place names; longer text (OCR, captions) is one-off and would fill the cache


def _normalize_token(text: str) -> str:
    # Pure and called ~150 times per scored search row (tags, locations, labels), over a small vocabulary:
    # memoized, scoring 4000 candidates spent half its CPU here and in its callers.
    text = str(text)
    if len(text) > _NORMALIZE_CACHE_MAX_CHARS:
        return _normalize_token_uncached(text)
    return _normalize_token_cached(text)


@lru_cache(maxsize=262144)
def _normalize_token_cached(text: str) -> str:
    return _normalize_token_uncached(text)


@lru_cache(maxsize=65536)
def _canonical_word(tok: str) -> str:
    tok = _TRUNCATED_LONE_S_REPAIRS.get(tok, tok)
    mapped = TOKEN_CANONICAL_MAP.get(tok, tok)
    return TOKEN_CANONICAL_MAP.get(mapped, _singularize_word(mapped))


def _normalize_token_uncached(text: str) -> str:
    text = str(text)
    folded = text if text.isascii() else unicodedata.normalize('NFKD', text).encode('ascii', 'ignore').decode('ascii')
    # Every run of other characters becomes ONE space, so no whitespace run is left to collapse afterwards.
    cleaned = _NON_ALNUM_RUNS.sub(' ', folded.lower()).strip()
    if not cleaned:
        return ''
    return ' '.join(_canonical_word(tok) for tok in cleaned.split(' ') if tok)


_UNPLEASANT_AUTO_TAG_KEYS = {_normalize_token(label) for label in UNPLEASANT_AUTO_TAG_LABELS}


def normalize_tags(tags: List[str]) -> List[str]:
    normalized: List[str] = []
    seen = set()
    for tag in tags:
        cleaned = _normalize_token(str(tag))
        if not cleaned:
            continue
        if ' ' in cleaned:
            continue
        if len(cleaned) > MAX_TAG_LENGTH:
            cleaned = cleaned[:MAX_TAG_LENGTH]
        if cleaned not in seen:
            normalized.append(cleaned)
            seen.add(cleaned)
        if len(normalized) >= MAX_TAGS_STORED:
            break
    return normalized


def is_unpleasant_auto_tag_label(label: str) -> bool:
    return _normalize_token(label) in _UNPLEASANT_AUTO_TAG_KEYS


def is_sensitive_auto_tag_label(label: str) -> bool:
    normalized = _normalize_token(label)
    return normalized in SENSITIVE_AUTO_TAG_LABELS or normalized in _UNPLEASANT_AUTO_TAG_KEYS


def _coerce_confidence(value, source: str) -> float:
    try:
        confidence = float(value)
    except Exception:
        confidence = SOURCE_DEFAULT_CONFIDENCE.get(str(source or '').strip(), 0.5)
    return round(max(0.0, min(confidence, 1.0)), 4)


def classify_tag_bucket(tag: str, source: str = '') -> str:
    normalized = _normalize_token(tag)
    if not normalized:
        return 'background'
    if normalized in PERSON_TAGS or str(source or '').strip() in {'ai_person', 'face'}:
        return 'person'
    if normalized in ANIMAL_TAGS:
        return 'animal'
    if normalized in FLOWER_TAGS:
        return 'flower'
    if normalized in PLANT_TAGS:
        return 'plant'
    if normalized in PLACE_TAGS or str(source or '').strip() == 'location':
        return 'place'
    if normalized in ACTION_TAGS or normalized.endswith('ing'):
        return 'action'
    if normalized in SEASON_TAGS:
        return 'season'
    if normalized in WEATHER_TAGS:
        return 'weather'
    if normalized in SCENE_TAGS:
        return 'scene'
    if normalized in BACKGROUND_HINT_TAGS:
        return 'background'
    return 'object'


def _tag_importance(record: Dict) -> float:
    confidence = _coerce_confidence(record.get('confidence'), str(record.get('source') or ''))
    bucket = str(record.get('bucket') or classify_tag_bucket(str(record.get('tag') or ''), str(record.get('source') or '')))
    source = str(record.get('source') or '')
    generic_penalty = 2.0 if str(record.get('tag') or '') in GENERIC_LOW_VALUE_TAGS else 0.0
    subject_bonus = 0.45 if record.get('role') == 'subject' else 0.0
    return round((confidence * 10.0) + BUCKET_RANK.get(bucket, 1.0) + SOURCE_RANK.get(source, 0.5) + subject_bonus - generic_penalty, 4)


def _tag_record(label: str, source: str, confidence=None, provenance: Optional[Dict] = None) -> Optional[Dict]:
    tag = _normalize_token(label)
    if not tag:
        return None
    if len(tag) > MAX_TAG_LENGTH:
        tag = tag[:MAX_TAG_LENGTH].strip()
    if not tag:
        return None
    source = str(source or 'ai_tag').strip() or 'ai_tag'
    confidence_value = _coerce_confidence(confidence, source)
    bucket = classify_tag_bucket(tag, source)
    low_value = tag in GENERIC_LOW_VALUE_TAGS
    record = {
        'tag': tag,
        'source': source,
        'confidence': confidence_value,
        'bucket': bucket,
        'role': 'subject' if bucket in {'animal', 'flower', 'object', 'person', 'place', 'plant', 'action'} else 'background',
        'lowValue': low_value,
        'provenance': provenance or {},
    }
    record['importance'] = _tag_importance(record)
    return record


def curate_tag_records(records: List[Dict], *, max_tags: int = MAX_TAGS_STORED) -> Dict[str, object]:
    best_by_tag: Dict[str, Dict] = {}
    weak_by_tag: Dict[str, Dict] = {}

    for item in records or []:
        if not isinstance(item, dict):
            continue
        record = _tag_record(
            str(item.get('label') or item.get('tag') or ''),
            str(item.get('source') or 'ai_tag'),
            item.get('confidence'),
            item.get('provenance') if isinstance(item.get('provenance'), dict) else {},
        )
        if not record:
            continue
        protected = record['source'] in {'user', 'stored'}
        if not protected and is_sensitive_auto_tag_label(record['tag']):
            continue
        if (
            not protected
            and (
                record['confidence'] < AI_TAG_MIN_CONFIDENCE
                or (record['lowValue'] and record['confidence'] < GENERIC_TAG_MIN_CONFIDENCE)
            )
        ):
            existing_weak = weak_by_tag.get(record['tag'])
            if existing_weak is None or record['importance'] > existing_weak['importance']:
                weak_by_tag[record['tag']] = record
            continue
        existing = best_by_tag.get(record['tag'])
        if existing is None or record['importance'] > existing['importance']:
            best_by_tag[record['tag']] = record

    ranked = sorted(best_by_tag.values(), key=lambda item: (-item['importance'], item['tag']))
    selected = ranked[:max(0, int(max_tags))]
    selected_tags = [item['tag'] for item in selected]
    selected_set = set(selected_tags)
    weak = sorted(
        [item for tag, item in weak_by_tag.items() if tag not in selected_set],
        key=lambda item: (-item['confidence'], item['tag']),
    )[:MAX_WEAK_TAGS_STORED]

    buckets: Dict[str, List[str]] = {}
    for item in selected:
        buckets.setdefault(item['bucket'], []).append(item['tag'])

    subject_tags = [item['tag'] for item in selected if item['role'] == 'subject']
    background_tags = [item['tag'] for item in selected if item['role'] == 'background']
    metadata = [
        {
            'tag': item['tag'],
            'source': item['source'],
            'confidence': item['confidence'],
            'importance': item['importance'],
            'bucket': item['bucket'],
            'role': item['role'],
            **({'provenance': item['provenance']} if item.get('provenance') else {}),
        }
        for item in selected
    ]
    return {
        'tags': selected_tags,
        'subjectTags': subject_tags,
        'backgroundTags': background_tags,
        'weakTags': [
            {
                'tag': item['tag'],
                'source': item['source'],
                'confidence': item['confidence'],
                'bucket': item['bucket'],
                'reason': 'low_confidence' if item['confidence'] < AI_TAG_MIN_CONFIDENCE else 'low_value',
            }
            for item in weak
        ],
        'tagBuckets': buckets,
        'tagMetadata': metadata,
    }


def parse_tags(raw_tags) -> List[str]:
    if isinstance(raw_tags, list):
        return normalize_tags([str(tag) for tag in raw_tags])
    if isinstance(raw_tags, str):
        try:
            parsed = json.loads(raw_tags)
            if isinstance(parsed, list):
                return normalize_tags([str(tag) for tag in parsed])
        except Exception:
            pass
    return []


def parse_json_list(raw_value) -> List[str]:
    if isinstance(raw_value, list):
        return normalize_tags([str(item) for item in raw_value])
    if isinstance(raw_value, str):
        try:
            parsed = json.loads(raw_value)
            if isinstance(parsed, list):
                return normalize_tags([str(item) for item in parsed])
        except Exception:
            pass
    return []


def prediction_tags(metadata: Dict) -> List[str]:
    try:
        processing = json.loads(metadata.get('processing_metadata', '{}') or '{}')
    except Exception:
        processing = {}
    if not isinstance(processing, dict):
        return []
    ai_vision = processing.get('client_ai_vision')
    if not isinstance(ai_vision, dict):
        return []
    predictions = ai_vision.get('predictions')
    if not isinstance(predictions, list):
        return []

    labels = []
    for item in predictions[:MAX_PREDICTION_TAGS]:
        if not isinstance(item, dict):
            continue
        try:
            score = float(item.get('score') or 0)
        except Exception:
            score = 0.0
        if score < PREDICTION_TAG_MIN_SCORE:
            continue
        label = str(item.get('label') or '')
        if is_sensitive_auto_tag_label(label):
            continue
        labels.append(label)
    return normalize_tags(labels)


def location_tags(metadata: Dict) -> List[str]:
    # Location is factual metadata, not a visual/user tag. Keep the raw
    # location fields searchable elsewhere, but do not let reverse-geocoded
    # city/region/country/address values become chips, semantic tags, or tag
    # embedding vocabulary.
    return []


@lru_cache(maxsize=65536)
def _location_tag_set_for(city: str, region: str, country: str, address: str) -> frozenset:
    values = set(normalize_tags([city, region, country, address])) | {'gps tagged', 'location metadata'}
    if values - {'gps tagged', 'location metadata'}:
        # Every spelling of the photo's own place ("Malmoe"/"Malmö"/"Malmo"),
        # not just the one the row happens to store.
        import place_names
        values |= place_names.own_place_terms(city, region, country)
    return frozenset(values)


def _location_metadata_tag_set(metadata: Dict) -> frozenset:
    # Rows of one place share the same four strings, so most rows hit the cache.
    return _location_tag_set_for(
        str(metadata.get('locationCity', '')), str(metadata.get('locationRegion', '')),
        str(metadata.get('locationCountry', '')), str(metadata.get('address', '')))


def gps_presence_tags(metadata: Dict) -> List[str]:
    return []


@lru_cache(maxsize=16384)
def _protected_tags_from_raw(raw: str) -> frozenset:
    try:
        parsed = json.loads(raw or '[]')
    except Exception:
        parsed = []
    protected = set()
    for item in parsed if isinstance(parsed, list) else []:
        if not isinstance(item, dict):
            continue
        tag = _normalize_token(str(item.get('tag') or item.get('label') or ''))
        source = str(item.get('source') or '').strip()
        if tag and source in {'user', 'stored'}:
            protected.add(tag)
    return frozenset(protected)


def _protected_sensitive_tag_set(metadata: Dict) -> frozenset:
    raw = metadata.get('tagMetadata', '[]')
    if isinstance(raw, str):
        return _protected_tags_from_raw(raw) if raw else frozenset()
    protected = set()
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        tag = _normalize_token(str(item.get('tag') or item.get('label') or ''))
        source = str(item.get('source') or '').strip()
        if tag and source in {'user', 'stored'}:
            protected.add(tag)
    return frozenset(protected)


def _drop_sensitive_auto_tags(normalized: List[str], protected) -> List[str]:
    return [tag for tag in normalized if not is_sensitive_auto_tag_label(tag) or tag in protected]


def strip_sensitive_auto_tags(tags: List[str], metadata: Dict) -> List[str]:
    return _drop_sensitive_auto_tags(normalize_tags(tags), _protected_sensitive_tag_set(metadata))


def _has_coordinates(metadata: Dict) -> bool:
    return bool(str(metadata.get('latitude') or '').strip()) and bool(str(metadata.get('longitude') or '').strip())


def location_contradicting_tags(tags: List[str], metadata: Dict) -> set:
    """Tags that name a place, country or nationality OTHER than the one the
    photo's GPS reverse-geocoded to. CLIP guesses places from how a scene
    looks (an aurora over Malmö came back as iceland/edmonton/canada/
    helsinki/scandinavia/icelandic); when the photo knows where it was taken
    those guesses are wrong by construction. Without coordinates and a
    geocoded place nothing can be contradicted, so the set is empty and the
    tags stay."""
    # A geocoded city/country can only have come from GPS (even when the
    # coordinates live only in EXIF, not in latitude/longitude), so the place
    # itself is the signal; contradicting_place_tags returns nothing without one.
    import place_names
    return place_names.contradicting_place_tags(
        tags,
        city=str(metadata.get('locationCity') or ''),
        region=str(metadata.get('locationRegion') or ''),
        country=str(metadata.get('locationCountry') or ''),
    )


def strip_location_metadata_tags(tags: List[str], metadata: Dict) -> List[str]:
    location_values = _location_metadata_tag_set(metadata)
    normalized = normalize_tags(tags)
    protected = _protected_sensitive_tag_set(metadata)
    contradicting = location_contradicting_tags([tag for tag in normalized if tag not in protected], metadata)
    if location_values:
        normalized = [tag for tag in normalized if tag not in location_values]
    if contradicting:
        normalized = [tag for tag in normalized if tag not in contradicting]
    # ``normalized`` is already normalized and only filtered since, so it is not normalized again.
    return _drop_sensitive_auto_tags(normalized, protected)


def visible_tags(metadata: Dict) -> List[str]:
    return strip_location_metadata_tags(parse_tags(metadata.get('tags', '[]')), metadata)


def face_presence_tags(metadata: Dict) -> List[str]:
    try:
        face_count = int(metadata.get('faceCount', 0) or 0)
    except Exception:
        face_count = 0

    if face_count <= 0:
        return []

    tags = ['face', 'person', 'portrait', 'human']
    if face_count == 1:
        tags.append('selfie')
    elif face_count == 2:
        tags.extend(['selfie', 'pair'])
    else:
        tags.extend(['people', 'group', 'family', 'crowd'])

    ai_person_label = _normalize_token(str(metadata.get('aiPersonLabel') or ''))
    if ai_person_label and not is_sensitive_auto_tag_label(ai_person_label):
        tags.append(ai_person_label)

    return normalize_tags(tags)


def effective_tags(metadata: Dict) -> List[str]:
    subjects = strip_location_metadata_tags(parse_json_list(metadata.get('subjectTags', '[]')), metadata)
    people = parse_json_list(metadata.get('peopleNames', '[]'))
    stored = visible_tags(metadata)
    objects = strip_location_metadata_tags(parse_json_list(metadata.get('objects', '[]')), metadata)
    background = strip_location_metadata_tags(parse_json_list(metadata.get('backgroundTags', '[]')), metadata)
    prediction = strip_location_metadata_tags(prediction_tags(metadata), metadata)
    location = location_tags(metadata)
    face = face_presence_tags(metadata)
    gps = gps_presence_tags(metadata)

    primary = normalize_tags(subjects + people + location)
    secondary = normalize_tags(stored + objects + background + prediction + face + gps)
    return primary + [tag for tag in secondary if tag not in primary]


def build_semantic_text(filename: str, metadata: Dict, *, tags: Optional[List[str]] = None) -> str:
    subject_tags = strip_location_metadata_tags(parse_json_list(metadata.get('subjectTags', '[]')), metadata)
    location = location_tags(metadata)
    semantic_candidates = set(normalize_tags(subject_tags + location))

    if not semantic_candidates:
        semantic_candidates = set(tags if tags is not None else effective_tags(metadata))

    text_parts = []
    for tag in sorted(semantic_candidates):
        text_parts.append(tag)

    for field in [filename, metadata.get('caption'), metadata.get('address'), metadata.get('locationCity'), metadata.get('locationRegion'), metadata.get('locationCountry')]:
        text = str(field or '').strip()
        if not text:
            continue
        for token in _normalize_token(text).split(' '):
            if token and token in semantic_candidates:
                text_parts.append(token)

    # OCR text is searchable verbatim (unlike filename/caption/etc above) since it's
    # literal document/sign content a user would search for directly, not noise to filter
    # against vision tags.
    ocr_text = str(metadata.get('ocrText') or '').strip()
    if ocr_text:
        for token in _normalize_token(ocr_text).split(' '):
            if token:
                text_parts.append(token)

    return ' '.join(dict.fromkeys(text_parts))[:10000]


_ROW_TEXT_FIELDS = (
    'subjectTags', 'peopleNames', 'tags', 'objects', 'backgroundTags', 'processing_metadata', 'tagMetadata',
    'aiPersonLabel', 'faceCount', 'locationCity', 'locationRegion', 'locationCountry', 'address', 'caption', 'ocrText',
)


@lru_cache(maxsize=16384)
def _row_text_features_cached(filename: str, values: tuple) -> Tuple[tuple, str]:
    metadata = dict(zip(_ROW_TEXT_FIELDS, values))
    tags = effective_tags(metadata)
    return tuple(tags), build_semantic_text(filename, metadata, tags=tags)


def row_text_features(filename: str, metadata: Dict) -> Tuple[List[str], str]:
    """(effective_tags, build_semantic_text) of one row. Both depend only on the row's own text fields, and the
    top rows of one query are mostly the top rows of the next, so repeated rows are served from a bounded cache."""
    values = tuple(metadata.get(name) for name in _ROW_TEXT_FIELDS)
    try:
        tags, semantic_text = _row_text_features_cached(filename, values)
    except TypeError:   # an unhashable field value (a list-valued column): compute directly
        tags = effective_tags(metadata)
        return tags, build_semantic_text(filename, metadata, tags=tags)
    return list(tags), semantic_text


def build_semantic_layers(filename: str, metadata: Dict) -> Dict[str, List[str]]:
    subject_tags = strip_location_metadata_tags(parse_json_list(metadata.get('subjectTags', '[]')), metadata)
    if not subject_tags:
        subject_tags = effective_tags(metadata)
    background_tags = strip_location_metadata_tags(parse_json_list(metadata.get('backgroundTags', '[]')), metadata)
    weak_payload = []
    if isinstance(metadata.get('weakTags'), str):
        try:
            parsed_weak = json.loads(metadata.get('weakTags', '[]') or '[]')
            weak_payload = parsed_weak if isinstance(parsed_weak, list) else []
        except Exception:
            weak_payload = []
    weak_tags = [
        str(item.get('tag') or '').strip()
        for item in weak_payload
        if isinstance(item, dict)
    ]
    return {
        'subjects': strip_sensitive_auto_tags(subject_tags, metadata),
        'locations': location_tags(metadata),
        'backgrounds': strip_sensitive_auto_tags(background_tags, metadata),
        'weak': strip_sensitive_auto_tags(weak_tags, metadata),
    }


def parse_search_query(query: str) -> Dict[str, List[str]]:
    clean = _normalize_token(query)
    if not clean:
        return {
            'subject': [],
            'location': [],
            'all': [],
            'expanded': [],
            'modifiers': [],
            'required_object': [],
            'exact_phrases': [],
        }

    split = re.split(r'\b(?:in|at|near|from)\b', clean, maxsplit=1)
    if len(split) == 2:
        subject_tokens = [token for token in split[0].split(' ') if token and token not in SEARCH_STOP_WORDS]
        location_part = re.split(r'\b(?:by|with|wearing|holding|beside|next to)\b', split[1], maxsplit=1)[0]
        location_tokens = [token for token in location_part.split(' ') if token and token not in SEARCH_STOP_WORDS]
    else:
        subject_tokens = [token for token in clean.split(' ') if token and token not in SEARCH_STOP_WORDS]
        location_tokens = []

    if not subject_tokens and location_tokens:
        subject_tokens = list(location_tokens)

    all_tokens = [token for token in clean.split(' ') if token and token not in SEARCH_STOP_WORDS]
    if not all_tokens:
        all_tokens = [token for token in clean.split(' ') if token]

    modifiers: List[str] = []
    required_object: List[str] = []
    exact_phrases: List[str] = []
    searchable_terms = [token for token in all_tokens if token not in MODIFIER_FILLER_WORDS]

    if len(all_tokens) >= 3 and all_tokens[1] in MODIFIER_FILLER_WORDS and all_tokens[2] in VISUAL_MODIFIERS:
        modifiers = [all_tokens[2]]
        required_object = [all_tokens[0]]
    elif len(searchable_terms) >= 2:
        for idx in range(len(searchable_terms) - 1):
            if searchable_terms[idx] in VISUAL_MODIFIERS and searchable_terms[idx + 1] not in VISUAL_MODIFIERS:
                modifiers = [searchable_terms[idx]]
                required_object = [searchable_terms[idx + 1]]
                break
        if not required_object:
            found_modifiers = [token for token in searchable_terms[:-1] if token in VISUAL_MODIFIERS]
            if found_modifiers and searchable_terms[-1] not in VISUAL_MODIFIERS:
                modifiers = found_modifiers[:1]
                required_object = [searchable_terms[-1]]

    if modifiers and required_object:
        modifier = modifiers[0]
        obj = required_object[0]
        exact_phrases = [
            f'{modifier} {obj}',
            f'wearing {modifier} {obj}',
            f'{obj} color {modifier}',
            f'{obj} colour {modifier}',
        ]

    expanded_terms = expand_search_terms(all_tokens)

    return {
        'subject': subject_tokens,
        'location': location_tokens,
        'all': all_tokens,
        'expanded': expanded_terms,
        'modifiers': modifiers,
        'required_object': required_object,
        'exact_phrases': exact_phrases,
    }


def _token_variants(token: str) -> List[str]:
    if not token:
        return []
    variants = [token]
    if token.endswith('ies') and len(token) > 4:
        variants.append(f'{token[:-3]}y')
    elif token.endswith('es') and len(token) > 3:
        if token[:-2].endswith(('s', 'x', 'z', 'ch', 'sh', 'o')):
            variants.append(token[:-2])
        else:
            variants.append(token[:-1])
    elif token.endswith('s') and len(token) > 3 and not token.endswith('ss'):
        variants.append(token[:-1])

    bases = list(variants)
    for base in bases:
        if base.endswith('y') and len(base) > 2:
            variants.append(f'{base[:-1]}ies')
        elif base.endswith(('s', 'x', 'z', 'ch', 'sh')):
            variants.append(f'{base}es')
        else:
            variants.append(f'{base}s')
    return list(dict.fromkeys(variants))


def expand_search_terms(tokens: List[str]) -> List[str]:
    expanded: List[str] = []
    seen = set(tokens)
    for token in tokens:
        for variant in _token_variants(token):
            normalized_variant = _normalize_token(variant)
            if normalized_variant and normalized_variant not in seen:
                expanded.append(normalized_variant)
                seen.add(normalized_variant)
        for related in SEMANTIC_TERM_EXPANSIONS.get(token, [])[:MAX_EXPANDED_TERMS_PER_TOKEN]:
            for part in _normalize_token(related).split(' '):
                if part and part not in seen:
                    expanded.append(part)
                    seen.add(part)
    return expanded



@lru_cache(maxsize=8192)
def _term_regex(token: str):
    """One word-bounded pattern matching ``token`` or any of its singular/plural variants."""
    variants = _token_variants(token)
    if not variants:
        return None
    return re.compile(r'\b(?:' + '|'.join(re.escape(variant) for variant in variants) + r')\b')


@lru_cache(maxsize=8192)
def _related_term_regex(token: str):
    return re.compile(rf'\b{re.escape(token)}[a-z0-9]*\b')


def _contains_term(text: str, token: str) -> bool:
    pattern = _term_regex(token)
    return pattern is not None and pattern.search(text) is not None


def _contains_related_term(text: str, token: str) -> bool:
    if not token:
        return False
    if _contains_term(text, token):
        return True
    if len(token) < 4:
        return False
    return _related_term_regex(token).search(text) is not None


def lexical_search_score(
    tokens: Dict[str, List[str]], filename: str, metadata: Dict, exif_data: Dict[str, str],
    *, tags: Optional[List[str]] = None, semantic_source: Optional[str] = None,
) -> float:
    """``tags`` / ``semantic_source`` are effective_tags / build_semantic_text of this same row when the
    caller already has them (scoring a row computes both anyway); omitted, they are computed here."""
    if tags is None:
        tags = effective_tags(metadata)
    filename_text = _normalize_token(filename)
    semantic_text = _normalize_token(
        semantic_source if semantic_source is not None else build_semantic_text(filename, metadata, tags=tags))
    subject_text = ' '.join([filename_text, semantic_text, _normalize_token(exif_data.get('Model', ''))])
    location_text = _normalize_token(' '.join([
        str(metadata.get('address', '')),
        str(metadata.get('locationCity', '')),
        str(metadata.get('locationRegion', '')),
        str(metadata.get('locationCountry', '')),
    ]))
    location_text_with_tags = _normalize_token(' '.join([
        location_text,
        ' '.join(tags),
    ]))

    subject_tokens = tokens.get('subject', [])
    location_tokens = tokens.get('location', [])
    all_tokens = tokens.get('all', [])
    expanded_tokens = tokens.get('expanded', [])
    modifiers = tokens.get('modifiers', [])
    required_object = tokens.get('required_object', [])
    exact_phrases = tokens.get('exact_phrases', [])

    if not all_tokens:
        return 0.0

    if location_tokens and not all(_contains_related_term(location_text_with_tags, token) for token in location_tokens):
        return 0.0

    score = 0.0
    if required_object:
        object_token = required_object[0]
        object_in_tags = any(variant in tags for variant in _token_variants(object_token))
        object_in_text = _contains_related_term(subject_text, object_token)
        if not object_in_tags and not object_in_text:
            return 0.0
        score += 6.0 if object_in_tags else 3.5

    modifier_matches = 0
    for modifier in modifiers:
        modifier_in_tags = modifier in tags
        modifier_in_text = _contains_related_term(subject_text, modifier)
        if modifier_in_tags or modifier_in_text:
            modifier_matches += 1
            score += 3.0 if modifier_in_tags else 1.5

    if modifiers and modifier_matches == len(modifiers):
        score += 12.0

    for phrase in exact_phrases:
        normalized_phrase = _normalize_token(phrase)
        if normalized_phrase and normalized_phrase in subject_text:
            score += 5.0

    for token in all_tokens:
        if token in tags:
            score += 3.0
        elif _contains_related_term(subject_text, token):
            score += 1.5
        if _contains_related_term(semantic_text, token):
            score += 2.0
        if _contains_related_term(location_text_with_tags, token):
            score += 2.5

    expanded_score = 0.0
    for token in expanded_tokens:
        if token in tags:
            expanded_score += 1.0
        elif _contains_related_term(subject_text, token):
            expanded_score += 0.7
        if _contains_related_term(semantic_text, token):
            expanded_score += 0.8
        if _contains_related_term(location_text_with_tags, token):
            expanded_score += 0.8
    score += min(expanded_score, 5.0)

    if subject_tokens and location_tokens:
        score += 3.0
    return score


def cosine_similarity(vec_a: List[float], vec_b: List[float]) -> float:
    if not vec_a or not vec_b:
        return 0.0
    n = min(len(vec_a), len(vec_b))
    if n == 0:
        return 0.0

    a = vec_a[:n]
    b = vec_b[:n]
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = sum(x * x for x in a) ** 0.5
    norm_b = sum(y * y for y in b) ** 0.5
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return dot / (norm_a * norm_b)
