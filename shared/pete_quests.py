"""Pumpkin Pete reward observations (not official reward guarantees).

Community source: https://github.com/01101010110/Pumpkin-Pete-Quests/blob/main/Quests.md
45 quest titles and reward amounts; option labels are brief Russian paraphrases.
No player accounts, original story text or screenshots are stored here.
"""
import math
import re
import unicodedata


def key(name):
    if not isinstance(name,str) or len(name)>160:
        return ""
    return re.sub(r"[^a-z0-9]", "", unicodedata.normalize("NFKD",name).lower())


# Follow-up prompts are included so the player knows which branch to choose.
QUESTS = {
    "Ancient Totem":[("Коснуться",{"Coins":100}),("Закопать",{"Stone":5})],
    "Bard's Visit":[("Дать грибы",{"Wild Mushroom":5,"Coins":50}),("Проигнорировать",{"Coins":50})],
    "Beach Banter":[("Исследовать → расшифровать карту вазы",{"Kale Seed":5}),("Проигнорировать",{"White Pansy":3}),("Исследовать → оставить вазу волнам",{"Coins":50})],
    "Bert's Portal":[("Исследовать → войти в кольцо",{"Gold":5}),("Проигнорировать",{"Red Pansy":3}),("Исследовать → отойти",{"Coins":50})],
    "Chase the Rainbow":[("Побежать за радугой",{"Gem":10}),("Проигнорировать",{"Coins":50})],
    "Chicken Race":[("Устроить гонку",{"Axe":5,"Coins":50}),("Оставить курицу",{"Kale":5})],
    "Cornwell's Curiosity":[("Библиотекарь",{"Coins":100,"Gem":5}),("Кузнец",{}),("Волшебник",{})],
    "Cornwell's Riddle":[("Исследовать → искать ответ",{"Kale":10}),("Исследовать → закрыть книгу",{"Coins":50}),("Проигнорировать",{"Coins":150})],
    "Desert Rune":[("Исследовать → коснуться руны",{"Corn":10}),("Проигнорировать",{"Coins":50}),("Исследовать → не трогать",{"Coins":50})],
    "Finley's Fish":[("Исследовать → закинуть удочку",{"Stone":5}),("Исследовать → посидеть на берегу",{"Coins":50}),("Проигнорировать",{"Purple Pansy":3})],
    "Fox Theft":[("Отпустить лису",{"Kale":5}),("Прогнать лису",{"Wild Mushroom":5})],
    "Gambit's Bet":[("Исследовать → искать сокровища",{"Wheat Seed":5}),("Исследовать → отказаться от ставки",{"Coins":50}),("Проигнорировать",{"Coins":50})],
    "Ghostly Harvest":[("Исследовать → расшифровать символ",{"Pumpkin":10}),("Исследовать → уйти от сияния",{"Coins":50}),("Проигнорировать",{"Iron":5})],
    "Goblin Dance Party":[("Присоединиться к танцам",{"Love Charm":15}),("Держаться в стороне",{"Stone":5})],
    "Goblin Scheme":[("Исследовать → войти в горное логово",{"Corn Seed":5}),("Исследовать → проигнорировать совет",{"Coins":50}),("Проигнорировать",{"Wood":5})],
    "Goblin Trade":[("Отказаться",{"Coins":50}),("Согласиться на обмен",{"Pickaxe":5})],
    "Goblin Upgrade":[("Согласиться",{"Rod":5,"Pickaxe":5}),("Отказаться",{"Coins":50})],
    "Golden Fish":[("Поймать рыбу",{"Gem":15}),("Отпустить",{"Coins":50})],
    "Grimbly's Feast":[("Исследовать → искать за водопадом",{"Gem":7}),("Проигнорировать",{"Coins":100}),("Исследовать → отказаться от рецепта",{"Coins":50})],
    "Help Old Cornwell":[("Помочь",{"Kale":5,"Love Charm":10}),("Проигнорировать",{"Coins":50})],
    "Jester's Prank":[("Проигнорировать",{"Gold":5}),("Исследовать → предупредить королеву",{"Coins":50}),("Исследовать → подменить корону",{"Pumpkin":10})],
    "Lost Pirate Map":[("Следовать карте",{"Gem":10}),("Проигнорировать",{"Coins":50})],
    "Lost Scroll":[("Исследовать → войти в тайную комнату",{"Celestine Seed":5}),("Проигнорировать",{"Red Pansy":3}),("Исследовать → выйти из библиотеки",{"Coins":50})],
    "Magic Storm":[("Танцевать под бурей",{"Axe":10}),("Спрятаться дома",{"Wood":5})],
    "Merchant's Mystery Box":[("Купить коробку",{"Axe":5}),("Отказаться",{"Coins":50}),("Проигнорировать (встречался такой вариант)",{"Wood":5})],
    "Miranda's Song":[("Исследовать → идти на звук",{"Carrot Seed":5}),("Проигнорировать",{"Coins":50}),("Исследовать → не слушать мелодию",{"Coins":50})],
    "Moonlight Crops":[("Дождаться утра",{"Coins":50}),("Собрать урожай",{"Kale":5,"Wood":10})],
    "Mushroom Circle":[("Войти в круг",{"Wild Mushroom":3}),("Обойти круг",{"Wood":5})],
    "Mysterious Merchant":[("Исследовать → светящаяся коробка",{"Kale Seed":3}),("Исследовать → деревянная коробка",{"Coins":100,"Wood":2}),("Проигнорировать",{"Wood":5})],
    "Mystic Well":[("Исследовать → бросить ценную вещь",{"Stone":5}),("Исследовать → сохранить вещи",{"Coins":50}),("Проигнорировать",{"Coins":50})],
    "Pete's Fishing Challenge":[("Соревноваться",{"Rod":5}),("Отказаться",{"Coins":50})],
    "Pete's Parade":[("Исследовать → обыскать сарай",{"Rod":5}),("Исследовать → оставить платформу",{"Coins":50}),("Проигнорировать",{"Yellow Pansy":3})],
    "Plaza Whispers":[("Исследовать → раскрыть тайну фонтана",{"Beetroot":10}),("Исследовать → уйти в ночь",{"Coins":50}),("Проигнорировать",{"Egg":5})],
    "Raven's Secret":[("Кузнец",{"Coins":100,"Gem":5}),("Искатель луны",{"Love Charm":5}),("Королева Виктория",{"Love Charm":5})],
    "Raven's Vision":[("Исследовать → ждать под луной",{"Gem":8}),("Проигнорировать",{"Red Pansy":3}),("Исследовать → пропустить ритуал",{"Coins":50})],
    "Sunken Bottle":[("Исследовать → обыскать берег",{"Iron Pickaxe":5}),("Проигнорировать",{"Coins":100}),("Исследовать → смять записку",{"Coins":50})],
    "Timmy's Trouble":[("Исследовать → идти по липкому следу",{"Honey":5}),("Проигнорировать",{"Coins":100}),("Исследовать → оставить улей",{"Coins":50})],
    "Treasure Dust":[("Исследовать → копать по указанию",{"Pumpkin Seed":5}),("Проигнорировать",{"Yellow Pansy":3}),("Исследовать → не нарушать границы",{"Coins":50})],
    "Treasure Scroll":[("Прочитать",{"Pickaxe":5}),("Сжечь",{"Wood":5})],
    "Tywin's Tax":[("Рассказать Рейвен → повредить ящик",{"Kale":10}),("Рассказать Рейвен → ничего не делать",{"Coins":100}),("Заплатить налог",{"Gem":3})],
    "Victoria's Command":[("Исследовать → пробраться в сад",{"Iron":5}),("Исследовать → уйти с поклоном",{"Coins":50}),("Проигнорировать",{"Carrot":10})],
    "Whispering Flowers":[("Прислушаться",{"Coins":100}),("Проигнорировать",{"Coins":50})],
    "Whispers in the Wind":[("Прислушаться → копать под деревом",{"Celestine Seed":5}),("Закрыть уши",{"Wood":5}),("Прислушаться → не слушать голоса",{"Coins":50})],
    "Wild Creature":[("Исследовать",{"Gem":5}),("Не рисковать",{"Stone":5})],
    "Wishing Well":[("Бросить монетку",{"Coins":200}),("Пройти мимо",{"Coins":50})],
}
# Inconsistent or unspecified costs in observed reports: show rewards, but
# do not claim a best *net* choice where choosing could consume something.
AMBIGUOUS_COST={"merchantsmysterybox","tywinstax","mysticwell","wishingwell","bardsvisit"}
_LOOKUP={key(name):name for name in QUESTS}
LABELS={
    "Coins":"монет","Gem":"гемов","Wood":"древесины","Stone":"камня","Iron":"железа","Gold":"золота",
    "Carrot":"моркови","Pumpkin":"тыквы","Kale":"кейла","Corn":"кукурузы","Beetroot":"свёклы",
    "Egg":"яиц","Honey":"мёда","Axe":"топоров","Pickaxe":"кирок","Iron Pickaxe":"железных кирок","Rod":"удочек",
    "Carrot Seed":"семян моркови","Pumpkin Seed":"семян тыквы","Wheat Seed":"семян пшеницы","Kale Seed":"семян кейла","Corn Seed":"семян кукурузы",
    "Celestine Seed":"семян Celestine","Wild Mushroom":"диких грибов","White Pansy":"белых анютиных глазок",
    "Red Pansy":"красных анютиных глазок","Purple Pansy":"фиолетовых анютиных глазок","Yellow Pansy":"жёлтых анютиных глазок","Love Charm":"Love Charm",
}


def find_quest(name):
    title=_LOOKUP.get(key(name))
    return (title,QUESTS[title]) if title else None


def option_value(reward,prices):
    total=0.0
    for name,count in reward.items():
        p=prices.get(name)
        if not isinstance(p,(int,float)) or isinstance(p,bool) or not math.isfinite(p) or p<0:
            return None
        total+=p*count
    return total


def best_options(options,prices):
    """Compare reward bundles. An unknown price is never treated as zero.
    Component-wise dominance still allows ranking a larger identical reward."""
    def not_worse(a,b):
        known=0.0
        for name in a.keys()|b.keys():
            diff=a.get(name,0)-b.get(name,0)
            p=prices.get(name)
            if isinstance(p,(int,float)) and not isinstance(p,bool) and math.isfinite(p) and p>=0:
                known+=diff*p
            elif diff<0:return False
        return known>=-1e-9
    return {i for i,(_,a) in enumerate(options) if all(not_worse(a,b) for _,b in options)}


def describe(name,prices):
    found=find_quest(name)
    if not found:return None
    title,options=found
    best=best_options(options,prices)
    lines=[]
    for i,(choice,items) in enumerate(options):
        reward=", ".join(f"{n} {LABELS.get(k,k)}" for k,n in items.items()) or "без награды"
        value=option_value(items,prices)
        estimate=" (≈ "+f"{value:.4f}".rstrip("0").rstrip(".").replace(".",",")+" FLOWER)" if value is not None and value>=.00005 else ""
        lines.append(("🏆 Лучший выбор: " if i in best else "• ")+choice+": "+reward+estimate)
    # This is gross reward value, not net profit; the bot's real options and
    # rewards may change. Don't present incomplete data as certainty.
    note="Награды по данным игроков."
    if best:note+=" Лучший выбор по стоимости самой награды."
    else:note+=" Сравнить все награды по цене пока нельзя."
    if key(title) in AMBIGUOUS_COST:note+=" Возможные расходы на выбор не учтены."
    return title+"\n"+"\n".join(lines)+"\n"+note
