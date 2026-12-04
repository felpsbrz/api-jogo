import asyncio
import json
import random
import secrets
import string
from collections import Counter
from contextlib import asynccontextmanager
from datetime import date, datetime, time, timedelta, timezone
from typing import Optional, Union

from fastapi import APIRouter, Depends, HTTPException, Query
from psycopg.rows import dict_row
from pydantic import BaseModel, Field

import users

FUSO = timezone(timedelta(hours=-3))
ALFA = string.ascii_uppercase + string.digits
MIN_EQUIPES = 8
MAX_EQUIPES = 16
PREP_MIN = 2
PARTIDA_MIN = 5
PERCENTUAL_TAXA = 5
RODADAS = (((0, 1), (2, 3)), ((0, 2), (1, 3)), ((0, 3), (1, 2)))

DDL = """
CREATE TABLE IF NOT EXISTS teq_torneios (
    id BIGSERIAL PRIMARY KEY,
    nome TEXT NOT NULL,
    descricao TEXT NOT NULL DEFAULT '',
    inicio TIMESTAMPTZ NOT NULL,
    premio BIGINT NOT NULL,
    taxa BIGINT NOT NULL DEFAULT 0,
    pago BOOLEAN NOT NULL,
    modalidade INT NOT NULL,
    criador_id BIGINT NOT NULL,
    status TEXT NOT NULL DEFAULT 'INSCRICOES',
    motivo_cancelamento TEXT,
    campeao_id BIGINT,
    vice_id BIGINT,
    placar_campeao INT,
    placar_vice INT,
    criado_em TIMESTAMPTZ NOT NULL DEFAULT now(),
    finalizado_em TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS teq_torneios_status ON teq_torneios (status, inicio);
CREATE TABLE IF NOT EXISTS teq_equipes (
    id BIGSERIAL PRIMARY KEY,
    torneio_id BIGINT NOT NULL REFERENCES teq_torneios(id),
    nome TEXT NOT NULL,
    codigo TEXT NOT NULL UNIQUE,
    criador_id BIGINT NOT NULL,
    criado_em TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS teq_equipes_nome ON teq_equipes (torneio_id, lower(nome));
CREATE TABLE IF NOT EXISTS teq_membros (
    id BIGSERIAL PRIMARY KEY,
    torneio_id BIGINT NOT NULL REFERENCES teq_torneios(id),
    equipe_id BIGINT NOT NULL REFERENCES teq_equipes(id),
    usuario_id BIGINT NOT NULL,
    UNIQUE (torneio_id, usuario_id)
);
CREATE INDEX IF NOT EXISTS teq_membros_equipe ON teq_membros (equipe_id);
CREATE TABLE IF NOT EXISTS teq_financeiro (
    id BIGSERIAL PRIMARY KEY,
    torneio_id BIGINT NOT NULL REFERENCES teq_torneios(id),
    usuario_id BIGINT NOT NULL,
    tipo TEXT NOT NULL,
    valor BIGINT NOT NULL,
    criado_em TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (torneio_id, usuario_id, tipo)
);
CREATE TABLE IF NOT EXISTS teq_grupos (
    torneio_id BIGINT NOT NULL REFERENCES teq_torneios(id),
    equipe_id BIGINT NOT NULL REFERENCES teq_equipes(id),
    grupo TEXT NOT NULL,
    posicao INT,
    jogos INT NOT NULL DEFAULT 0,
    vitorias INT NOT NULL DEFAULT 0,
    derrotas INT NOT NULL DEFAULT 0,
    saldo INT NOT NULL DEFAULT 0,
    pontos INT NOT NULL DEFAULT 0,
    PRIMARY KEY (torneio_id, equipe_id)
);
CREATE TABLE IF NOT EXISTS teq_partidas (
    id BIGSERIAL PRIMARY KEY,
    torneio_id BIGINT NOT NULL REFERENCES teq_torneios(id),
    fase TEXT NOT NULL,
    rotulo TEXT NOT NULL,
    grupo TEXT,
    jogo INT,
    ordem INT NOT NULL,
    equipe_a BIGINT NOT NULL,
    equipe_b BIGINT NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDENTE',
    prep_inicio TIMESTAMPTZ,
    prep_fim TIMESTAMPTZ,
    partida_inicio TIMESTAMPTZ,
    partida_limite TIMESTAMPTZ,
    partida_fim TIMESTAMPTZ,
    vencedor_id BIGINT,
    placar_a INT,
    placar_b INT,
    wo BOOLEAN NOT NULL DEFAULT FALSE
);
CREATE INDEX IF NOT EXISTS teq_partidas_torneio ON teq_partidas (torneio_id, fase, ordem);
CREATE INDEX IF NOT EXISTS teq_partidas_ativas ON teq_partidas (status) WHERE status IN ('PREPARACAO', 'EM_ANDAMENTO');
CREATE TABLE IF NOT EXISTS teq_ready (
    partida_id BIGINT NOT NULL REFERENCES teq_partidas(id),
    usuario_id BIGINT NOT NULL,
    equipe_id BIGINT NOT NULL,
    ready BOOLEAN NOT NULL DEFAULT FALSE,
    PRIMARY KEY (partida_id, usuario_id)
);
CREATE TABLE IF NOT EXISTS teq_sorteios (
    id BIGSERIAL PRIMARY KEY,
    torneio_id BIGINT NOT NULL,
    contexto TEXT NOT NULL,
    detalhe TEXT NOT NULL,
    criado_em TIMESTAMPTZ NOT NULL DEFAULT now()
)
"""

SQL_DUE = "(status = 'PREPARACAO' AND prep_fim <= now()) OR (status = 'EM_ANDAMENTO' AND partida_limite <= now())"

_pronto = False
_trava = asyncio.Lock()
_tarefa = None


async def _q(conn, sql, p=()):
    cur = conn.cursor(row_factory=dict_row)
    await cur.execute(sql, p)
    return await cur.fetchall()


async def _q1(conn, sql, p=()):
    r = await _q(conn, sql, p)
    return r[0] if r else None


async def _x(conn, sql, p=()):
    await conn.execute(sql, p)


@asynccontextmanager
async def _tx():
    async with users.pool.connection() as conn:
        async with conn.transaction():
            yield conn


async def _criar_tabelas():
    async with _tx() as conn:
        await _x(conn, "SELECT pg_advisory_xact_lock(7701)")
        for s in DDL.split(";"):
            if s.strip():
                await _x(conn, s)


async def iniciar():
    global _pronto, _tarefa
    if _pronto:
        return
    async with _trava:
        if _pronto:
            return
        await _criar_tabelas()
        _tarefa = asyncio.create_task(_loop())
        _pronto = True


async def parar():
    global _pronto, _tarefa
    if _tarefa:
        _tarefa.cancel()
        try:
            await _tarefa
        except asyncio.CancelledError:
            pass
        _tarefa = None
    _pronto = False


router = APIRouter(prefix="/torneio-equipes", dependencies=[Depends(iniciar)])


class Auth(BaseModel):
    cod_token: str = Field(min_length=1, max_length=64)
    nick: str = Field(min_length=1, max_length=32)


class CriarTorneio(Auth):
    nome: str = Field(min_length=1, max_length=60)
    descricao: str = Field("", max_length=300)
    data: date
    horario: time
    premio: int = Field(ge=0, le=10000)
    pago: bool = False
    modalidade: Union[int, str]


class CriarEquipe(Auth):
    torneio_id: int
    nome: str = Field(min_length=1, max_length=16)


class EntrarEquipe(Auth):
    torneio_id: int
    codigo: str = Field(min_length=1, max_length=16)


class TorneioRef(Auth):
    torneio_id: int


class Ready(Auth):
    partida_id: int
    ready: bool = True


class Resultado(Auth):
    partida_id: int
    equipe_vencedora_id: int


async def _auth(b):
    u = await users.buscar_usuario(b.cod_token, b.nick)
    if not u:
        raise HTTPException(401, "cod_token ou nick inválidos.")
    return u


def _modalidade(v):
    try:
        n = int(str(v).lower().split("v")[0])
    except ValueError:
        n = 0
    if not 1 <= n <= 5:
        raise HTTPException(422, "Modalidade inválida.")
    return n


async def _log(conn, tid, contexto, detalhe):
    await _x(conn, "INSERT INTO teq_sorteios (torneio_id, contexto, detalhe) VALUES (%s, %s, %s)", (tid, contexto, detalhe))


async def _debitar(conn, tid, uid, tipo, valor):
    r = await _q1(
        conn,
        "INSERT INTO teq_financeiro (torneio_id, usuario_id, tipo, valor) VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING id",
        (tid, uid, tipo, valor),
    )
    if not r:
        raise HTTPException(409, "Cobrança já registrada.")
    r = await _q1(
        conn,
        "UPDATE usuarios SET diamantes = diamantes - %s WHERE id = %s AND diamantes >= %s RETURNING diamantes",
        (valor, uid, valor),
    )
    if not r:
        raise HTTPException(402, "Saldo insuficiente de diamantes.")
    return r["diamantes"]


async def _creditar(conn, tid, uid, tipo, valor):
    r = await _q1(
        conn,
        "INSERT INTO teq_financeiro (torneio_id, usuario_id, tipo, valor) VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING id",
        (tid, uid, tipo, valor),
    )
    if r:
        await _x(conn, "UPDATE usuarios SET diamantes = diamantes + %s WHERE id = %s", (valor, uid))
    return bool(r)


async def _cobrar(conn, t, u):
    if t["taxa"] <= 0:
        return u["diamantes"]
    return await _debitar(conn, t["id"], u["id"], "INSCRICAO", t["taxa"])


async def _reembolsar_inscricoes(conn, tid, mantidas):
    rows = await _q(
        conn,
        "SELECT m.usuario_id, f.valor FROM teq_membros m "
        "JOIN teq_financeiro f ON f.torneio_id = m.torneio_id AND f.usuario_id = m.usuario_id AND f.tipo = 'INSCRICAO' "
        "WHERE m.torneio_id = %s AND NOT (m.equipe_id = ANY(%s::bigint[]))",
        (tid, mantidas),
    )
    for r in rows:
        await _creditar(conn, tid, r["usuario_id"], "REEMBOLSO_INSCRICAO", r["valor"])


async def _cancelar(conn, t, motivo):
    await _x(
        conn,
        "UPDATE teq_torneios SET status = 'CANCELADO', motivo_cancelamento = %s, finalizado_em = now() WHERE id = %s",
        (motivo, t["id"]),
    )
    await _reembolsar_inscricoes(conn, t["id"], [])
    await _creditar(conn, t["id"], t["criador_id"], "REEMBOLSO_PREMIO", t["premio"])


async def _torneio_aberto(conn, tid, trava=""):
    t = await _q1(conn, f"SELECT *, inicio <= now() AS encerrado FROM teq_torneios WHERE id = %s {trava}", (tid,))
    if not t:
        raise HTTPException(404, "Torneio inexistente.")
    if t["status"] in ("CANCELADO", "FINALIZADO"):
        raise HTTPException(409, "Torneio indisponível.")
    if t["status"] != "INSCRICOES" or t["encerrado"]:
        raise HTTPException(409, "Inscrições encerradas.")
    return t


async def _ocupadas(conn, eid):
    r = await _q1(conn, "SELECT count(*) AS n FROM teq_membros WHERE equipe_id = %s", (eid,))
    return r["n"]


async def _nova_partida(conn, tid, fase, rotulo, a, b, ordem, grupo=None, jogo=None):
    await _x(
        conn,
        "INSERT INTO teq_partidas (torneio_id, fase, rotulo, grupo, jogo, ordem, equipe_a, equipe_b) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
        (tid, fase, rotulo, grupo, jogo, ordem, a, b),
    )


async def _ativar_proximas(conn, tid):
    t = await _q1(conn, "SELECT status FROM teq_torneios WHERE id = %s", (tid,))
    r = await _q1(
        conn,
        "SELECT min(ordem) AS o FROM teq_partidas WHERE torneio_id = %s AND fase = %s AND status <> 'FINALIZADA'",
        (tid, t["status"]),
    )
    if not r or r["o"] is None:
        return
    ativadas = await _q(
        conn,
        "UPDATE teq_partidas SET status = 'PREPARACAO', prep_inicio = now(), prep_fim = now() + make_interval(mins => %s) "
        "WHERE torneio_id = %s AND fase = %s AND ordem = %s AND status = 'PENDENTE' RETURNING id, equipe_a, equipe_b",
        (PREP_MIN, tid, t["status"], r["o"]),
    )
    for p in ativadas:
        await _x(
            conn,
            "INSERT INTO teq_ready (partida_id, usuario_id, equipe_id) SELECT %s, usuario_id, equipe_id FROM teq_membros WHERE equipe_id IN (%s, %s)",
            (p["id"], p["equipe_a"], p["equipe_b"]),
        )


def _ordenar(stats, jogos, sortear):
    blocos = {}
    for e, chave in stats.items():
        blocos.setdefault(chave, []).append(e)
    ordem, sorteios = [], []
    for chave in sorted(blocos, reverse=True):
        bloco = sorted(blocos[chave])
        if len(bloco) > 1:
            direto = {e: sum(1 for v, p in jogos if v == e and p in bloco) for e in bloco}
            sub = {}
            for e in bloco:
                sub.setdefault(direto[e], []).append(e)
            bloco = []
            for k in sorted(sub, reverse=True):
                grp = sub[k]
                if len(grp) > 1 and sortear:
                    random.shuffle(grp)
                    sorteios.append(list(grp))
                bloco += grp
        ordem += bloco
    return ordem, sorteios


async def _atualizar_posicoes(conn, tid, grupo, final):
    linhas = await _q(conn, "SELECT equipe_id, pontos, saldo FROM teq_grupos WHERE torneio_id = %s AND grupo = %s", (tid, grupo))
    stats = {r["equipe_id"]: (r["pontos"], r["saldo"]) for r in linhas}
    partidas = await _q(
        conn,
        "SELECT vencedor_id, equipe_a, equipe_b FROM teq_partidas WHERE torneio_id = %s AND fase = 'GRUPOS' AND grupo = %s AND status = 'FINALIZADA'",
        (tid, grupo),
    )
    jogos = [(r["vencedor_id"], r["equipe_b"] if r["vencedor_id"] == r["equipe_a"] else r["equipe_a"]) for r in partidas]
    ordem, sorteios = _ordenar(stats, jogos, final)
    for i, e in enumerate(ordem, 1):
        await _x(conn, "UPDATE teq_grupos SET posicao = %s WHERE torneio_id = %s AND equipe_id = %s", (i, tid, e))
    for s in sorteios:
        await _log(conn, tid, f"DESEMPATE_GRUPO_{grupo}", json.dumps(s))


async def _montar_grupos(conn, tid, equipes):
    random.shuffle(equipes)
    grupos = {string.ascii_uppercase[i]: equipes[i * 4:(i + 1) * 4] for i in range(len(equipes) // 4)}
    await _log(conn, tid, "SORTEIO_GRUPOS", json.dumps(grupos))
    for g, eq in grupos.items():
        for e in eq:
            await _x(conn, "INSERT INTO teq_grupos (torneio_id, equipe_id, grupo) VALUES (%s, %s, %s)", (tid, e, g))
        for r, rodada in enumerate(RODADAS, 1):
            for i, j in rodada:
                await _nova_partida(conn, tid, "GRUPOS", f"{g}{r}", eq[i], eq[j], r, grupo=g)
        await _atualizar_posicoes(conn, tid, g, False)


async def _posicao(conn, tid, grupo, n):
    r = await _q1(conn, "SELECT equipe_id FROM teq_grupos WHERE torneio_id = %s AND grupo = %s AND posicao = %s", (tid, grupo, n))
    return r["equipe_id"]


async def _fim_grupos(conn, tid):
    rows = await _q(conn, "SELECT DISTINCT grupo FROM teq_grupos WHERE torneio_id = %s ORDER BY grupo", (tid,))
    nomes = [r["grupo"] for r in rows]
    pos = {}
    for g in nomes:
        await _atualizar_posicoes(conn, tid, g, True)
        pos[g] = (await _posicao(conn, tid, g, 1), await _posicao(conn, tid, g, 2))
    if len(nomes) == 2:
        (a1, a2), (b1, b2) = pos["A"], pos["B"]
        await _x(conn, "UPDATE teq_torneios SET status = 'SEMI' WHERE id = %s", (tid,))
        await _nova_partida(conn, tid, "SEMI", "SF1", a1, b2, 1)
        await _nova_partida(conn, tid, "SEMI", "SF2", b1, a2, 1)
        return
    await _x(conn, "UPDATE teq_torneios SET status = 'QUARTAS' WHERE id = %s", (tid,))
    for i, g in enumerate(nomes, 1):
        await _nova_partida(conn, tid, "QUARTAS", f"QF{i}", pos[g][0], pos[g][1], 1)


async def _criar_semis(conn, tid):
    rows = await _q(conn, "SELECT rotulo, vencedor_id FROM teq_partidas WHERE torneio_id = %s AND fase = 'QUARTAS'", (tid,))
    v = {r["rotulo"]: r["vencedor_id"] for r in rows}
    await _x(conn, "UPDATE teq_torneios SET status = 'SEMI' WHERE id = %s", (tid,))
    await _nova_partida(conn, tid, "SEMI", "SF1", v["QF1"], v["QF2"], 1)
    await _nova_partida(conn, tid, "SEMI", "SF2", v["QF3"], v["QF4"], 1)


async def _criar_final(conn, tid):
    rows = await _q(conn, "SELECT rotulo, vencedor_id FROM teq_partidas WHERE torneio_id = %s AND fase = 'SEMI'", (tid,))
    v = {r["rotulo"]: r["vencedor_id"] for r in rows}
    await _x(conn, "UPDATE teq_torneios SET status = 'FINAL' WHERE id = %s", (tid,))
    await _nova_partida(conn, tid, "FINAL", "FINAL1", v["SF1"], v["SF2"], 1, jogo=1)


async def _finalizar_torneio(conn, tid, campeao, vice, pc, pv):
    t = await _q1(conn, "SELECT premio FROM teq_torneios WHERE id = %s", (tid,))
    membros = await _q(conn, "SELECT usuario_id FROM teq_membros WHERE equipe_id = %s ORDER BY id", (campeao,))
    parte = t["premio"] // len(membros)
    resto = t["premio"] - parte * len(membros)
    for i, m in enumerate(membros):
        await _creditar(conn, tid, m["usuario_id"], "PREMIO_PAGO", parte + (resto if i == 0 else 0))
    await _x(
        conn,
        "UPDATE teq_torneios SET status = 'FINALIZADO', campeao_id = %s, vice_id = %s, placar_campeao = %s, placar_vice = %s, finalizado_em = now() WHERE id = %s",
        (campeao, vice, pc, pv, tid),
    )


async def _checar_final(conn, tid):
    jogos = await _q(conn, "SELECT vencedor_id, equipe_a, equipe_b FROM teq_partidas WHERE torneio_id = %s AND fase = 'FINAL' ORDER BY jogo", (tid,))
    placar = Counter(j["vencedor_id"] for j in jogos)
    a, b = jogos[0]["equipe_a"], jogos[0]["equipe_b"]
    for campeao, vice in ((a, b), (b, a)):
        if placar[campeao] >= 2:
            await _finalizar_torneio(conn, tid, campeao, vice, placar[campeao], placar[vice])
            return
    n = len(jogos) + 1
    await _nova_partida(conn, tid, "FINAL", f"FINAL{n}", a, b, n, jogo=n)


async def _avancar(conn, tid):
    t = await _q1(conn, "SELECT status FROM teq_torneios WHERE id = %s", (tid,))
    r = await _q1(
        conn,
        "SELECT count(*) FILTER (WHERE status <> 'FINALIZADA') AS pend FROM teq_partidas WHERE torneio_id = %s AND fase = %s",
        (tid, t["status"]),
    )
    if r["pend"] == 0:
        if t["status"] == "GRUPOS":
            await _fim_grupos(conn, tid)
        elif t["status"] == "QUARTAS":
            await _criar_semis(conn, tid)
        elif t["status"] == "SEMI":
            await _criar_final(conn, tid)
        elif t["status"] == "FINAL":
            await _checar_final(conn, tid)
    await _ativar_proximas(conn, tid)


async def _finalizar_partida(conn, p, vencedor, wo):
    pa = 1 if vencedor == p["equipe_a"] else 0
    await _x(
        conn,
        "UPDATE teq_partidas SET status = 'FINALIZADA', vencedor_id = %s, placar_a = %s, placar_b = %s, wo = %s, partida_fim = now() WHERE id = %s",
        (vencedor, pa, 1 - pa, wo, p["id"]),
    )
    if p["fase"] == "GRUPOS":
        perdedor = p["equipe_b"] if pa else p["equipe_a"]
        await _x(
            conn,
            "UPDATE teq_grupos SET jogos = jogos + 1, vitorias = vitorias + 1, saldo = saldo + 1, pontos = pontos + 3 WHERE torneio_id = %s AND equipe_id = %s",
            (p["torneio_id"], vencedor),
        )
        await _x(
            conn,
            "UPDATE teq_grupos SET jogos = jogos + 1, derrotas = derrotas + 1, saldo = saldo - 1 WHERE torneio_id = %s AND equipe_id = %s",
            (p["torneio_id"], perdedor),
        )
        await _atualizar_posicoes(conn, p["torneio_id"], p["grupo"], False)
    await _avancar(conn, p["torneio_id"])


async def _sortear_vencedor(conn, p, contexto):
    v = random.choice([p["equipe_a"], p["equipe_b"]])
    await _log(conn, p["torneio_id"], contexto, json.dumps({"partida": p["id"], "equipes": [p["equipe_a"], p["equipe_b"]], "vencedor": v}))
    return v


async def _prontos(conn, pid, eid):
    r = await _q1(conn, "SELECT count(*) FILTER (WHERE ready) AS n FROM teq_ready WHERE partida_id = %s AND equipe_id = %s", (pid, eid))
    return r["n"]


async def _processar_partida(conn, p):
    if p["status"] == "EM_ANDAMENTO":
        await _finalizar_partida(conn, p, await _sortear_vencedor(conn, p, "TEMPO_ESGOTADO"), False)
        return
    ra = await _prontos(conn, p["id"], p["equipe_a"])
    rb = await _prontos(conn, p["id"], p["equipe_b"])
    if ra and rb:
        await _x(
            conn,
            "UPDATE teq_partidas SET status = 'EM_ANDAMENTO', partida_inicio = now(), partida_limite = now() + make_interval(mins => %s) WHERE id = %s",
            (PARTIDA_MIN, p["id"]),
        )
    elif ra:
        await _finalizar_partida(conn, p, p["equipe_a"], True)
    elif rb:
        await _finalizar_partida(conn, p, p["equipe_b"], True)
    else:
        await _finalizar_partida(conn, p, await _sortear_vencedor(conn, p, "WO_DUPLO"), True)


async def _iniciar_torneio(conn, tid):
    t = await _q1(conn, "SELECT * FROM teq_torneios WHERE id = %s", (tid,))
    rows = await _q(
        conn,
        "SELECT e.id FROM teq_equipes e WHERE e.torneio_id = %s AND EXISTS (SELECT 1 FROM teq_membros m WHERE m.equipe_id = e.id) "
        "ORDER BY (SELECT count(*) FROM teq_membros m WHERE m.equipe_id = e.id) DESC, e.id",
        (tid,),
    )
    completas = [r["id"] for r in rows]
    if len(completas) < MIN_EQUIPES:
        await _cancelar(conn, t, f"Menos de {MIN_EQUIPES} equipes inscritas.")
        return
    escolhidas = completas[:MAX_EQUIPES if len(completas) >= MAX_EQUIPES else MIN_EQUIPES]
    await _reembolsar_inscricoes(conn, tid, escolhidas)
    await _x(conn, "UPDATE teq_torneios SET status = 'GRUPOS' WHERE id = %s", (tid,))
    await _montar_grupos(conn, tid, escolhidas)
    await _ativar_proximas(conn, tid)


async def _tick():
    async with _tx() as conn:
        for r in await _q(conn, "SELECT id FROM teq_torneios WHERE status = 'INSCRICOES' AND inicio <= now() FOR UPDATE SKIP LOCKED"):
            await _iniciar_torneio(conn, r["id"])
    async with users.pool.connection() as conn:
        ids = await _q(conn, f"SELECT DISTINCT torneio_id FROM teq_partidas WHERE {SQL_DUE}")
    for r in ids:
        async with _tx() as conn:
            if not await _q1(conn, "SELECT id FROM teq_torneios WHERE id = %s FOR UPDATE SKIP LOCKED", (r["torneio_id"],)):
                continue
            for p in await _q(conn, f"SELECT * FROM teq_partidas WHERE torneio_id = %s AND ({SQL_DUE}) ORDER BY id", (r["torneio_id"],)):
                await _processar_partida(conn, p)


async def _loop():
    while True:
        try:
            await _tick()
        except Exception as e:
            print(f"aviso: torneiodeEquipes ({e})")
        await asyncio.sleep(2)


@router.post("/criar")
async def criar_torneio(b: CriarTorneio):
    nome = b.nome.strip()
    if not nome:
        raise HTTPException(422, "Nome inválido.")
    mod = _modalidade(b.modalidade)
    inicio = datetime.combine(b.data, b.horario, tzinfo=FUSO)
    if inicio <= datetime.now(FUSO):
        raise HTTPException(422, "Data e horário de início devem ser futuros.")
    u = await _auth(b)
    taxa = (b.premio * PERCENTUAL_TAXA + 99) // 100 if b.pago else 0
    async with _tx() as conn:
        t = await _q1(
            conn,
            "INSERT INTO teq_torneios (nome, descricao, inicio, premio, taxa, pago, modalidade, criador_id) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id, inicio",
            (nome, b.descricao.strip(), inicio, b.premio, taxa, b.pago, mod, u["id"]),
        )
        saldo = await _debitar(conn, t["id"], u["id"], "PREMIO_RESERVA", b.premio)
    return {
        "mensagem": "Torneio criado com sucesso.",
        "torneio_id": t["id"],
        "inicio": t["inicio"],
        "premio": b.premio,
        "taxa_inscricao": taxa,
        "diamantes": saldo,
    }


@router.post("/cancelar")
async def cancelar_torneio(b: TorneioRef):
    u = await _auth(b)
    async with _tx() as conn:
        t = await _q1(conn, "SELECT * FROM teq_torneios WHERE id = %s FOR UPDATE", (b.torneio_id,))
        if not t:
            raise HTTPException(404, "Torneio inexistente.")
        if t["criador_id"] != u["id"]:
            raise HTTPException(403, "Apenas o criador pode cancelar o torneio.")
        if t["status"] != "INSCRICOES":
            raise HTTPException(409, "Torneio indisponível.")
        await _cancelar(conn, t, "Cancelado pelo criador.")
    return {"mensagem": "Torneio cancelado."}


@router.post("/equipe/criar")
async def criar_equipe(b: CriarEquipe):
    nome = b.nome.strip()
    if not 2 <= len(nome) <= 4:
        raise HTTPException(422, "O nome da equipe deve ter de 2 a 4 caracteres.")
    u = await _auth(b)
    async with _tx() as conn:
        t = await _torneio_aberto(conn, b.torneio_id, "FOR SHARE")
        if await _q1(conn, "SELECT 1 FROM teq_membros WHERE torneio_id = %s AND usuario_id = %s", (t["id"], u["id"])):
            raise HTTPException(409, "Você já participa de outra equipe neste torneio.")
        eid, codigo = None, None
        for _ in range(8):
            codigo = "".join(secrets.choice(ALFA) for _ in range(4))
            r = await _q1(
                conn,
                "INSERT INTO teq_equipes (torneio_id, nome, codigo, criador_id) VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING id",
                (t["id"], nome, codigo, u["id"]),
            )
            if r:
                eid = r["id"]
                break
            if await _q1(conn, "SELECT 1 FROM teq_equipes WHERE torneio_id = %s AND lower(nome) = lower(%s)", (t["id"], nome)):
                raise HTTPException(409, "Já existe uma equipe com esse nome neste torneio.")
        if not eid:
            raise HTTPException(503, "Não foi possível gerar o código da equipe.")
        await _x(conn, "INSERT INTO teq_membros (torneio_id, equipe_id, usuario_id) VALUES (%s, %s, %s)", (t["id"], eid, u["id"]))
        saldo = await _cobrar(conn, t, u)
    return {
        "mensagem": "Equipe criada com sucesso.",
        "equipe_id": eid,
        "nome": nome,
        "codigo": codigo,
        "taxa": t["taxa"],
        "vagas": t["modalidade"] - 1,
        "diamantes": saldo,
    }


@router.get("/equipe/buscar")
async def buscar_equipe(torneio_id: int, codigo: str):
    async with users.pool.connection() as conn:
        t = await _torneio_aberto(conn, torneio_id)
        e = await _q1(conn, "SELECT id, nome, torneio_id FROM teq_equipes WHERE codigo = %s", (codigo.strip().upper(),))
        if not e or e["torneio_id"] != t["id"]:
            raise HTTPException(404, "Código inexistente.")
        vagas = t["modalidade"] - await _ocupadas(conn, e["id"])
    return {"mensagem": "Equipe encontrada.", "equipe_id": e["id"], "nome": e["nome"], "vagas": vagas, "taxa": t["taxa"]}


@router.post("/equipe/entrar")
async def entrar_equipe(b: EntrarEquipe):
    u = await _auth(b)
    async with _tx() as conn:
        t = await _torneio_aberto(conn, b.torneio_id, "FOR SHARE")
        e = await _q1(conn, "SELECT * FROM teq_equipes WHERE codigo = %s FOR UPDATE", (b.codigo.strip().upper(),))
        if not e or e["torneio_id"] != t["id"]:
            raise HTTPException(404, "Código inexistente.")
        ocupadas = await _ocupadas(conn, e["id"])
        if ocupadas >= t["modalidade"]:
            raise HTTPException(409, "Equipe completa.")
        r = await _q1(
            conn,
            "INSERT INTO teq_membros (torneio_id, equipe_id, usuario_id) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING RETURNING id",
            (t["id"], e["id"], u["id"]),
        )
        if not r:
            raise HTTPException(409, "Você já participa de outra equipe neste torneio.")
        saldo = await _cobrar(conn, t, u)
    return {
        "mensagem": "Você entrou na equipe com sucesso.",
        "equipe_id": e["id"],
        "nome": e["nome"],
        "taxa": t["taxa"],
        "vagas": t["modalidade"] - ocupadas - 1,
        "diamantes": saldo,
    }


@router.post("/equipe/minha")
async def minha_equipe(b: TorneioRef):
    u = await _auth(b)
    async with users.pool.connection() as conn:
        e = await _q1(
            conn,
            "SELECT e.id, e.nome, e.codigo FROM teq_membros m JOIN teq_equipes e ON e.id = m.equipe_id WHERE m.torneio_id = %s AND m.usuario_id = %s",
            (b.torneio_id, u["id"]),
        )
        if not e:
            raise HTTPException(404, "Você não participa deste torneio.")
        membros = await _q(
            conn,
            "SELECT u.id, u.nick FROM teq_membros m JOIN usuarios u ON u.id = m.usuario_id WHERE m.equipe_id = %s ORDER BY m.id",
            (e["id"],),
        )
    return {"equipe": e, "membros": membros}


@router.post("/minha-partida")
async def minha_partida(b: TorneioRef):
    u = await _auth(b)
    async with users.pool.connection() as conn:
        p = await _q1(
            conn,
            "SELECT p.id, p.fase, p.rotulo, p.status FROM teq_partidas p "
            "JOIN teq_membros m ON m.torneio_id = p.torneio_id AND m.usuario_id = %s AND m.equipe_id IN (p.equipe_a, p.equipe_b) "
            "WHERE p.torneio_id = %s AND p.status IN ('PREPARACAO', 'EM_ANDAMENTO') ORDER BY p.id LIMIT 1",
            (u["id"], b.torneio_id),
        )
    return {"partida": p}


@router.post("/partida/ready")
async def partida_ready(b: Ready):
    u = await _auth(b)
    async with _tx() as conn:
        p = await _q1(conn, "SELECT status, prep_fim > now() AS aberta FROM teq_partidas WHERE id = %s", (b.partida_id,))
        if not p:
            raise HTTPException(404, "Partida inexistente.")
        if not await _q1(conn, "SELECT 1 FROM teq_ready WHERE partida_id = %s AND usuario_id = %s", (b.partida_id, u["id"])):
            raise HTTPException(403, "Você não participa desta partida.")
        if p["status"] != "PREPARACAO" or not p["aberta"]:
            raise HTTPException(409, "Preparação encerrada.")
        await _x(conn, "UPDATE teq_ready SET ready = %s WHERE partida_id = %s AND usuario_id = %s", (b.ready, b.partida_id, u["id"]))
    return {"mensagem": "READY" if b.ready else "NOT READY", "ready": b.ready}


@router.post("/partida/resultado")
async def partida_resultado(b: Resultado):
    u = await _auth(b)
    async with _tx() as conn:
        ref = await _q1(conn, "SELECT torneio_id FROM teq_partidas WHERE id = %s", (b.partida_id,))
        if not ref:
            raise HTTPException(404, "Partida inexistente.")
        await _x(conn, "SELECT id FROM teq_torneios WHERE id = %s FOR UPDATE", (ref["torneio_id"],))
        p = await _q1(conn, "SELECT * FROM teq_partidas WHERE id = %s", (b.partida_id,))
        if p["status"] != "EM_ANDAMENTO":
            raise HTTPException(409, "A partida não está em andamento.")
        if not await _q1(conn, "SELECT 1 FROM teq_ready WHERE partida_id = %s AND usuario_id = %s", (p["id"], u["id"])):
            raise HTTPException(403, "Você não participa desta partida.")
        if b.equipe_vencedora_id not in (p["equipe_a"], p["equipe_b"]):
            raise HTTPException(422, "Equipe vencedora inválida.")
        await _finalizar_partida(conn, p, b.equipe_vencedora_id, False)
    return {"mensagem": "Resultado registrado."}


@router.get("")
async def listar_torneios(status: Optional[str] = None, limite: int = Query(20, ge=1, le=100)):
    async with users.pool.connection() as conn:
        rows = await _q(
            conn,
            "SELECT t.id, t.nome, t.descricao, t.inicio, t.premio, t.taxa, t.pago, t.modalidade, t.status, "
            "(SELECT count(*) FROM teq_equipes e WHERE e.torneio_id = t.id) AS equipes, "
            "(SELECT count(*) FROM teq_membros m WHERE m.torneio_id = t.id) AS jogadores "
            "FROM teq_torneios t WHERE (%(s)s::text IS NULL OR t.status = %(s)s) ORDER BY t.inicio DESC LIMIT %(l)s",
            {"s": status, "l": limite},
        )
    return {"torneios": rows}


@router.get("/historico")
async def historico(limite: int = Query(20, ge=1, le=100)):
    async with users.pool.connection() as conn:
        rows = await _q(
            conn,
            "SELECT t.id, t.nome, t.status, t.premio, t.motivo_cancelamento, t.finalizado_em, c.nome AS campeao, v.nome AS vice, "
            "t.placar_campeao, t.placar_vice FROM teq_torneios t "
            "LEFT JOIN teq_equipes c ON c.id = t.campeao_id LEFT JOIN teq_equipes v ON v.id = t.vice_id "
            "WHERE t.status IN ('FINALIZADO', 'CANCELADO') ORDER BY t.finalizado_em DESC NULLS LAST LIMIT %s",
            (limite,),
        )
    return {"historico": rows}


@router.get("/partida/{pid}")
async def estado_partida(pid: int):
    async with users.pool.connection() as conn:
        p = await _q1(
            conn,
            "SELECT p.id, p.torneio_id, p.fase, p.rotulo, p.status, p.wo, p.vencedor_id, p.placar_a, p.placar_b, "
            "p.equipe_a, ea.nome AS nome_a, p.equipe_b, eb.nome AS nome_b, p.prep_fim, p.partida_limite, "
            "greatest(0, extract(epoch FROM p.prep_fim - now()))::int AS prep_restante, "
            "greatest(0, extract(epoch FROM p.partida_limite - now()))::int AS partida_restante "
            "FROM teq_partidas p JOIN teq_equipes ea ON ea.id = p.equipe_a JOIN teq_equipes eb ON eb.id = p.equipe_b WHERE p.id = %s",
            (pid,),
        )
        if not p:
            raise HTTPException(404, "Partida inexistente.")
        ready = await _q(
            conn,
            "SELECT r.equipe_id, u.nick, r.ready FROM teq_ready r JOIN usuarios u ON u.id = r.usuario_id WHERE r.partida_id = %s ORDER BY r.equipe_id, u.nick",
            (pid,),
        )
    return {"partida": p, "jogadores": ready}


@router.get("/{tid}")
async def detalhes(tid: int):
    async with users.pool.connection() as conn:
        t = await _q1(conn, "SELECT * FROM teq_torneios WHERE id = %s", (tid,))
        if not t:
            raise HTTPException(404, "Torneio inexistente.")
        equipes = await _q(
            conn,
            "SELECT e.id, e.nome, coalesce(array_agg(u.nick ORDER BY m.id) FILTER (WHERE u.id IS NOT NULL), '{}') AS membros "
            "FROM teq_equipes e LEFT JOIN teq_membros m ON m.equipe_id = e.id LEFT JOIN usuarios u ON u.id = m.usuario_id "
            "WHERE e.torneio_id = %s GROUP BY e.id ORDER BY e.id",
            (tid,),
        )
    for e in equipes:
        e["vagas"] = t["modalidade"] - len(e["membros"])
    return {"torneio": t, "equipes": equipes}


@router.get("/{tid}/classificacao")
async def classificacao(tid: int):
    async with users.pool.connection() as conn:
        rows = await _q(
            conn,
            "SELECT g.grupo, g.posicao, e.id AS equipe_id, e.nome AS equipe, g.jogos, g.vitorias, g.derrotas, g.saldo, g.pontos "
            "FROM teq_grupos g JOIN teq_equipes e ON e.id = g.equipe_id WHERE g.torneio_id = %s ORDER BY g.grupo, g.posicao",
            (tid,),
        )
    out = {}
    for r in rows:
        out.setdefault(r["grupo"], []).append(r)
    return {"grupos": out}


@router.get("/{tid}/partidas")
async def partidas(tid: int):
    async with users.pool.connection() as conn:
        rows = await _q(
            conn,
            "SELECT p.id, p.fase, p.rotulo, p.grupo, p.jogo, p.ordem, p.status, p.wo, p.vencedor_id, p.placar_a, p.placar_b, "
            "p.equipe_a, ea.nome AS nome_a, p.equipe_b, eb.nome AS nome_b, p.prep_fim, p.partida_limite "
            "FROM teq_partidas p JOIN teq_equipes ea ON ea.id = p.equipe_a JOIN teq_equipes eb ON eb.id = p.equipe_b "
            "WHERE p.torneio_id = %s ORDER BY p.id",
            (tid,),
        )
    return {"partidas": rows}


@router.get("/{tid}/historico")
async def historico_torneio(tid: int):
    async with users.pool.connection() as conn:
        t = await _q1(
            conn,
            "SELECT t.*, c.nome AS campeao, v.nome AS vice FROM teq_torneios t "
            "LEFT JOIN teq_equipes c ON c.id = t.campeao_id LEFT JOIN teq_equipes v ON v.id = t.vice_id WHERE t.id = %s",
            (tid,),
        )
        if not t:
            raise HTTPException(404, "Torneio inexistente.")
        jogos = await _q(
            conn,
            "SELECT id, fase, rotulo, vencedor_id, placar_a, placar_b, wo, partida_inicio, partida_fim FROM teq_partidas WHERE torneio_id = %s ORDER BY id",
            (tid,),
        )
        sorteios = await _q(conn, "SELECT contexto, detalhe, criado_em FROM teq_sorteios WHERE torneio_id = %s ORDER BY id", (tid,))
        financeiro = await _q(conn, "SELECT usuario_id, tipo, valor, criado_em FROM teq_financeiro WHERE torneio_id = %s ORDER BY id", (tid,))
    return {"torneio": t, "partidas": jogos, "sorteios": sorteios, "financeiro": financeiro}
