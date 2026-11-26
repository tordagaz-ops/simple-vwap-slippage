"""Localization: English (default), Spanish, Russian.

The active language is resolved at start-up from, in order:
``MCP_LOCALE``, ``LANGUAGE``, ``LANG``. Anything unsupported falls back to
English, so the server never fails because of a locale.

Every table must define the same keys; ``tests/test_unit.py`` asserts that, so
a missing translation surfaces as a test failure rather than as an English
sentence in the middle of a Russian reply.
"""

from __future__ import annotations

import os
import re
from typing import Iterable

__all__ = ["DEFAULT_LOCALE", "SUPPORTED_LOCALES", "Locale", "detect_locale"]

DEFAULT_LOCALE = "en"
SUPPORTED_LOCALES = ("en", "es", "ru")

MESSAGES: dict[str, dict[str, str]] = {
    "en": {
        "server.instructions": (
            "Bybit spot order books priced as VWAP. get_order_book shows the "
            "ladder and the spread, quote_market_order prices one market order "
            "and reports its slippage, get_slippage_curve compares several "
            "sizes against the same snapshot, check_order_constraints validates "
            "an order against the pair's limits, and search_symbols finds a "
            "listed pair. Public market data only: no API key, no account, and "
            "no order is ever placed."
        ),
        "tool.get_order_book.title": "Read a Bybit spot order book",
        "tool.quote_market_order.title": "Price a market order as VWAP",
        "tool.get_slippage_curve.title": "Compare slippage across sizes",
        "tool.check_order_constraints.title": "Validate an order against exchange rules",
        "tool.search_symbols.title": "Find a Bybit spot pair",
        "tool.get_order_book.description": (
            "Return the live Bybit spot order book for one pair: best bid and "
            "ask, the spread in basis points, both ladders and the total "
            "resting size per side plus a bid/ask imbalance ratio. Prices are "
            "in the quote currency and sizes in the base currency. Use it to "
            "see liquidity before quoting a trade. Example: symbol='BTCUSDT', "
            "depth=20."
        ),
        "tool.quote_market_order.description": (
            "Price a market order against the current Bybit spot book and "
            "report the VWAP, the slippage versus the best price, whether the "
            "book is deep enough, and the number of levels consumed. 'amount' "
            "is sized in the quote currency (USDT) for a buy and in base coins "
            "for a sell, which is how each side is normally described; pass "
            "amount_unit to override. Slippage is expressed as a "
            "fraction and in basis points and is always positive when the fill "
            "is worse than the touch. No order is placed. Example: "
            "symbol='BTCUSDT', side='buy', amount=5000."
        ),
        "tool.get_slippage_curve.description": (
            "Price the same order at several sizes against one snapshot of the "
            "book, which is what you want for a slippage table: separate calls "
            "would each fetch a different book and the points would not be "
            "comparable. Returns one point per size with its VWAP, slippage in "
            "basis points, levels consumed and whether it was fully fillable. "
            "Example: symbol='BTCUSDT', side='sell', amounts=[100, 1000, "
            "10000]."
        ),
        "tool.check_order_constraints.description": (
            "Check a proposed order against the pair's published rules before "
            "sending it: minimum and maximum quantity, minimum and maximum "
            "notional, quantity precision and price tick. Returns "
            "valid=true with an empty issue list, or the exact rules broken "
            "with their limits. This validates only; nothing is sent to the "
            "exchange. Example: symbol='BTCUSDT', quantity=0.0001, "
            "price=95000."
        ),
        "tool.search_symbols.description": (
            "Search the pairs Bybit lists on spot by symbol, base coin or quote "
            "coin and return the trading rules of each match. Use it when you "
            "are not sure a pair exists, or which quote currency it trades "
            "against -- the same coin often has USDT, USDC and BTC pairs. "
            "Example: query='PEPE', quote_coin='USDT'."
        ),
        "param.symbol": (
            "Spot pair in Bybit notation, base coin first, such as 'BTCUSDT', "
            "'ETHUSDT' or 'PEPEUSDC'. Case does not matter here."
        ),
        "param.side": "'buy' to consume the asks, 'sell' to consume the bids.",
        "param.amount": (
            "Order size. Buy orders are sized in the quote currency (USDT) by "
            "default and sell orders in base coins; pass amount_unit to say "
            "otherwise."
        ),
        "param.amount_unit": (
            "'quote' sizes the order by how much USDT you spend or receive; "
            "'base' by how many coins you buy or sell. The default is 'quote' "
            "for a buy and 'base' for a sell, which is how each side is "
            "normally described."
        ),
        "param.amounts": (
            "Two to twelve order sizes to price against the same book, for "
            "example [100, 1000, 10000]."
        ),
        "param.depth": (
            "How many levels per side to fetch and return, from 1 to 1000. "
            "Bybit only serves 1, 5, 25, 50, 100, 200, 500 and 1000 levels, so "
            "the value is rounded up to the nearest of those."
        ),
        "param.max_levels": (
            "How deep to walk the book while pricing, from 1 to 1000. The "
            "default of 200 covers most retail orders; raise it for large ones."
        ),
        "param.quantity": "Order size in base coins, for example 0.05 BTC.",
        "param.price": (
            "Optional limit price in the quote currency. Checked against the "
            "pair's tick size."
        ),
        "param.query": (
            "Text to look for in a symbol or base coin, for example 'PEPE'. "
            "Leave it empty to list the most liquid pairs."
        ),
        "param.quote_coin": (
            "Optional quote currency filter, for example 'USDT' or 'USDC'."
        ),
        "param.limit": "Maximum number of pairs to return, between 1 and 100. Defaults to 20.",
        "err.empty_symbol": (
            "No pair was given. Pass a Bybit symbol such as 'BTCUSDT'."
        ),
        "err.invalid_symbol": (
            "'{symbol}' is not a usable pair name. Use Bybit notation such as "
            "'BTCUSDT' or 'ETHUSDC'."
        ),
        "err.unknown_symbol": (
            "Bybit does not list a spot pair called '{symbol}'. Call "
            "search_symbols with the coin's name to find the exact pair name."
        ),
        "err.invalid_side": (
            "'{side}' is not a side. Use 'buy' or 'sell'."
        ),
        "err.empty_amount": "No order size was given. Pass a number such as 1000.",
        "err.invalid_amount": (
            "'{value}' is not a usable order size. Pass a positive number such "
            "as 1000 or 0.05."
        ),
        "err.empty_amounts": (
            "No sizes were given. Pass a list such as [100, 1000, 10000]."
        ),
        "err.too_many_amounts": (
            "{count} sizes were given, but at most {limit} can be priced in one "
            "call. Split them across several calls."
        ),
        "err.invalid_amount_unit": (
            "'{value}' is not an amount unit. Use 'quote' for USDT or 'base' "
            "for coins."
        ),
        "err.invalid_depth": (
            "{value} is not a usable depth. Pass a whole number of levels "
            "between 1 and {limit}."
        ),
        "err.invalid_max_levels": (
            "{value} is not a usable depth. Pass a whole number of levels "
            "between 1 and {limit}."
        ),
        "err.invalid_max_results": (
            "{value} is not a usable result count. Pass a whole number between "
            "1 and {limit}."
        ),
        "err.empty_quantity": (
            "No quantity was given. Pass the order size in base coins, for "
            "example 0.05."
        ),
        "err.invalid_quantity": (
            "'{value}' is not a usable quantity. Pass a positive number such as "
            "0.05."
        ),
        "err.invalid_price": (
            "'{value}' is not a usable price. Pass a positive number in the "
            "quote currency, or omit it."
        ),
        "err.empty_book": (
            "Bybit returned an empty order book for {symbol}, so there is no "
            "price to quote. This usually means the pair is halted; try again "
            "in a moment."
        ),
        "err.timeout": "Bybit did not answer in time. Try again in a moment.",
        "err.network_error": (
            "Could not reach Bybit. Check the connection and try again."
        ),
        "err.upstream_unavailable": (
            "Bybit's market data service is temporarily unavailable. Try again "
            "later."
        ),
        "err.upstream_rejected": (
            "Bybit rejected the request. Check the argument values."
        ),
        "err.bad_payload": (
            "Bybit returned a response in an unexpected format."
        ),
        "err.missing_param": (
            "Bybit said a required parameter was missing, which usually means "
            "the symbol was empty."
        ),
        "err.invalid_limit": (
            "Bybit refused the requested depth. This server snaps the depth to "
            "a supported width, so retry and report the message if it persists."
        ),
        "issue.not_trading": (
            "The pair reports status '{status}', so it is not accepting orders."
        ),
        "issue.min_quantity": (
            "Quantity {value} is below the minimum order size of {minimum}."
        ),
        "issue.max_quantity": (
            "Quantity {value} is above the maximum order size of {maximum}."
        ),
        "issue.min_notional": (
            "The order is worth {value} in the quote currency, below the "
            "minimum notional of {minimum}."
        ),
        "issue.max_notional": (
            "The order is worth {value} in the quote currency, above the "
            "maximum notional of {maximum}."
        ),
        "issue.tick_size": (
            "Price {value} is not a multiple of the tick size {tick}."
        ),
        "issue.quantity_precision": (
            "Quantity {value} has more decimals than the {decimals} the pair "
            "accepts."
        ),
        "msg.partial_fill": (
            "Only {filled} of the requested {amount} could be filled from the "
            "levels fetched, so this VWAP covers a partial order. Raise "
            "max_levels for a deeper book or split the order."
        ),
        "msg.no_matches": (
            "No spot pair matched '{query}'. Try the coin's ticker or part of "
            "it, for example 'PEPE'."
        ),
        "msg.no_issues": (
            "The order satisfies every published rule for this pair."
        ),
    },
    "es": {
        "server.instructions": (
            "Libros de órdenes del mercado spot de Bybit valorados como VWAP. "
            "get_order_book muestra la escalera y el diferencial, "
            "quote_market_order valora una orden a mercado e indica su "
            "deslizamiento, get_slippage_curve compara varios tamaños contra la "
            "misma instantánea, check_order_constraints valida una orden contra "
            "los límites del par y search_symbols encuentra un par listado. "
            "Solo datos públicos de mercado: sin clave de API, sin cuenta y "
            "nunca se envía una orden."
        ),
        "tool.get_order_book.title": "Ver el libro de órdenes spot de Bybit",
        "tool.quote_market_order.title": "Valorar una orden a mercado como VWAP",
        "tool.get_slippage_curve.title": "Comparar el deslizamiento por tamaño",
        "tool.check_order_constraints.title": "Validar una orden según las reglas del exchange",
        "tool.search_symbols.title": "Buscar un par spot de Bybit",
        "tool.get_order_book.description": (
            "Devuelve el libro de órdenes spot de Bybit en vivo para un par: "
            "mejor compra y mejor venta, el diferencial en puntos básicos, "
            "ambas escaleras y el tamaño total en reposo por lado, además de "
            "una ratio de desequilibrio compra/venta. Los precios están en la "
            "moneda cotizada y los tamaños en la moneda base. Úsalo para ver la "
            "liquidez antes de valorar una operación. Ejemplo: "
            "symbol='BTCUSDT', depth=20."
        ),
        "tool.quote_market_order.description": (
            "Valora una orden a mercado contra el libro spot actual de Bybit e "
            "informa del VWAP, del deslizamiento frente al mejor precio, de si "
            "el libro tiene profundidad suficiente y de cuántos niveles se "
            "consumieron. 'amount' se mide en la moneda cotizada (USDT) al "
            "comprar y en monedas base al vender, que es como se describe cada "
            "lado habitualmente; usa amount_unit para indicar otra cosa. "
            "El deslizamiento se da como fracción y en puntos básicos y siempre "
            "es positivo cuando la ejecución es peor que el mejor precio. No se "
            "envía ninguna orden. Ejemplo: symbol='BTCUSDT', side='buy', "
            "amount=5000."
        ),
        "tool.get_slippage_curve.description": (
            "Valora la misma orden con varios tamaños contra una única "
            "instantánea del libro, que es lo que hace falta para una tabla de "
            "deslizamiento: llamadas separadas traerían libros distintos y los "
            "puntos no serían comparables. Devuelve un punto por tamaño con su "
            "VWAP, el deslizamiento en puntos básicos, los niveles consumidos y "
            "si se pudo ejecutar completo. Ejemplo: symbol='BTCUSDT', "
            "side='sell', amounts=[100, 1000, 10000]."
        ),
        "tool.check_order_constraints.description": (
            "Comprueba una orden propuesta contra las reglas publicadas del par "
            "antes de enviarla: cantidad mínima y máxima, nominal mínimo y "
            "máximo, precisión de la cantidad y tick del precio. Devuelve "
            "valid=true con una lista de problemas vacía, o las reglas "
            "incumplidas exactamente con sus límites. Solo valida; no se envía "
            "nada al exchange. Ejemplo: symbol='BTCUSDT', quantity=0.0001, "
            "price=95000."
        ),
        "tool.search_symbols.description": (
            "Busca entre los pares que Bybit lista en spot por símbolo, moneda "
            "base o moneda cotizada y devuelve las reglas de cada coincidencia. "
            "Úsalo si no estás seguro de que un par exista o contra qué moneda "
            "cotiza: la misma moneda suele tener pares en USDT, USDC y BTC. "
            "Ejemplo: query='PEPE', quote_coin='USDT'."
        ),
        "param.symbol": (
            "Par spot en notación de Bybit, con la moneda base primero, por "
            "ejemplo 'BTCUSDT', 'ETHUSDT' o 'PEPEUSDC'. Aquí las mayúsculas no "
            "importan."
        ),
        "param.side": (
            "'buy' para consumir las ventas, 'sell' para consumir las compras."
        ),
        "param.amount": (
            "Tamaño de la orden. Al comprar se mide en la moneda cotizada "
            "(USDT) por defecto y al vender en monedas base; usa amount_unit "
            "para indicar otra cosa."
        ),
        "param.amount_unit": (
            "'quote' dimensiona la orden por cuántos USDT gastas o recibes; "
            "'base' por cuántas monedas compras o vendes. Por defecto es "
            "'quote' al comprar y 'base' al vender, que es como se describe "
            "cada lado habitualmente."
        ),
        "param.amounts": (
            "Entre dos y doce tamaños de orden a valorar contra el mismo libro, "
            "por ejemplo [100, 1000, 10000]."
        ),
        "param.depth": (
            "Cuántos niveles por lado traer y devolver, de 1 a 1000. Bybit solo "
            "sirve 1, 5, 25, 50, 100, 200, 500 y 1000 niveles, así que el valor "
            "se redondea hacia arriba al más cercano de esos."
        ),
        "param.max_levels": (
            "Hasta qué profundidad recorrer el libro al valorar, de 1 a 1000. El "
            "valor por defecto de 200 cubre la mayoría de órdenes minoristas; "
            "auméntalo para órdenes grandes."
        ),
        "param.quantity": "Tamaño de la orden en monedas base, por ejemplo 0,05 BTC.",
        "param.price": (
            "Precio límite opcional en la moneda cotizada. Se comprueba contra "
            "el tick del par."
        ),
        "param.query": (
            "Texto a buscar en el símbolo o en la moneda base, por ejemplo "
            "'PEPE'. Déjalo vacío para listar los pares más líquidos."
        ),
        "param.quote_coin": (
            "Filtro opcional por moneda cotizada, por ejemplo 'USDT' o 'USDC'."
        ),
        "param.limit": (
            "Número máximo de pares a devolver, entre 1 y 100. Por defecto 20."
        ),
        "err.empty_symbol": (
            "No se indicó ningún par. Pasa un símbolo de Bybit como 'BTCUSDT'."
        ),
        "err.invalid_symbol": (
            "'{symbol}' no es un nombre de par utilizable. Usa la notación de "
            "Bybit, por ejemplo 'BTCUSDT' o 'ETHUSDC'."
        ),
        "err.unknown_symbol": (
            "Bybit no lista ningún par spot llamado '{symbol}'. Llama a "
            "search_symbols con el nombre de la moneda para encontrar el nombre "
            "exacto del par."
        ),
        "err.invalid_side": (
            "'{side}' no es un lado de la orden. Usa 'buy' o 'sell'."
        ),
        "err.empty_amount": (
            "No se indicó ningún tamaño de orden. Pasa un número como 1000."
        ),
        "err.invalid_amount": (
            "'{value}' no es un tamaño de orden utilizable. Pasa un número "
            "positivo como 1000 o 0,05."
        ),
        "err.empty_amounts": (
            "No se indicaron tamaños. Pasa una lista como [100, 1000, 10000]."
        ),
        "err.too_many_amounts": (
            "Se indicaron {count} tamaños, pero como máximo se pueden valorar "
            "{limit} en una llamada. Repártelos en varias llamadas."
        ),
        "err.invalid_amount_unit": (
            "'{value}' no es una unidad de importe. Usa 'quote' para USDT o "
            "'base' para monedas."
        ),
        "err.invalid_depth": (
            "{value} no es una profundidad utilizable. Pasa un número entero de "
            "niveles entre 1 y {limit}."
        ),
        "err.invalid_max_levels": (
            "{value} no es una profundidad utilizable. Pasa un número entero de "
            "niveles entre 1 y {limit}."
        ),
        "err.invalid_max_results": (
            "{value} no es un número de resultados utilizable. Pasa un número "
            "entero entre 1 y {limit}."
        ),
        "err.empty_quantity": (
            "No se indicó ninguna cantidad. Pasa el tamaño de la orden en "
            "monedas base, por ejemplo 0,05."
        ),
        "err.invalid_quantity": (
            "'{value}' no es una cantidad utilizable. Pasa un número positivo "
            "como 0,05."
        ),
        "err.invalid_price": (
            "'{value}' no es un precio utilizable. Pasa un número positivo en la "
            "moneda cotizada, u omítelo."
        ),
        "err.empty_book": (
            "Bybit devolvió un libro de órdenes vacío para {symbol}, así que no "
            "hay precio que valorar. Normalmente significa que el par está "
            "detenido; inténtalo en un momento."
        ),
        "err.timeout": (
            "Bybit no respondió a tiempo. Inténtalo de nuevo en un momento."
        ),
        "err.network_error": (
            "No se pudo contactar con Bybit. Comprueba la conexión e inténtalo "
            "de nuevo."
        ),
        "err.upstream_unavailable": (
            "El servicio de datos de mercado de Bybit no está disponible "
            "temporalmente. Inténtalo más tarde."
        ),
        "err.upstream_rejected": (
            "Bybit rechazó la solicitud. Revisa los argumentos."
        ),
        "err.bad_payload": (
            "Bybit devolvió una respuesta con un formato inesperado."
        ),
        "err.missing_param": (
            "Bybit indicó que faltaba un parámetro obligatorio, lo que suele "
            "significar que el símbolo estaba vacío."
        ),
        "err.invalid_limit": (
            "Bybit rechazó la profundidad solicitada. Este servidor ajusta la "
            "profundidad a un ancho admitido, así que reintenta y comunica el "
            "mensaje si persiste."
        ),
        "issue.not_trading": (
            "El par informa el estado '{status}', así que no acepta órdenes."
        ),
        "issue.min_quantity": (
            "La cantidad {value} está por debajo del tamaño mínimo de {minimum}."
        ),
        "issue.max_quantity": (
            "La cantidad {value} supera el tamaño máximo de {maximum}."
        ),
        "issue.min_notional": (
            "La orden vale {value} en la moneda cotizada, por debajo del nominal "
            "mínimo de {minimum}."
        ),
        "issue.max_notional": (
            "La orden vale {value} en la moneda cotizada, por encima del nominal "
            "máximo de {maximum}."
        ),
        "issue.tick_size": (
            "El precio {value} no es múltiplo del tick {tick}."
        ),
        "issue.quantity_precision": (
            "La cantidad {value} tiene más decimales de los {decimals} que "
            "admite el par."
        ),
        "msg.partial_fill": (
            "Solo se pudieron ejecutar {filled} de los {amount} solicitados con "
            "los niveles obtenidos, así que este VWAP corresponde a una orden "
            "parcial. Sube max_levels para un libro más profundo o divide la "
            "orden."
        ),
        "msg.no_matches": (
            "Ningún par spot coincide con '{query}'. Prueba con el ticker de la "
            "moneda o parte de él, por ejemplo 'PEPE'."
        ),
        "msg.no_issues": (
            "La orden cumple todas las reglas publicadas para este par."
        ),
    },
    "ru": {
        "server.instructions": (
            "Книги заявок спотового рынка Bybit со средней ценой исполнения "
            "(VWAP). get_order_book показывает стакан и спред, "
            "quote_market_order рассчитывает рыночную заявку и её "
            "проскальзывание, get_slippage_curve сравнивает несколько объёмов "
            "на одном срезе стакана, check_order_constraints проверяет заявку "
            "по лимитам пары, а search_symbols находит торгуемую пару. Только "
            "публичные рыночные данные: без ключа API, без аккаунта, заявки не "
            "выставляются."
        ),
        "tool.get_order_book.title": "Стакан спотового рынка Bybit",
        "tool.quote_market_order.title": "Расчёт рыночной заявки по VWAP",
        "tool.get_slippage_curve.title": "Проскальзывание по объёмам",
        "tool.check_order_constraints.title": "Проверка заявки по правилам биржи",
        "tool.search_symbols.title": "Поиск спотовой пары Bybit",
        "tool.get_order_book.description": (
            "Возвращает текущий стакан спотового рынка Bybit по одной паре: "
            "лучшую цену покупки и продажи, спред в базисных пунктах, обе "
            "стороны стакана и суммарный объём заявок на каждой стороне, а "
            "также коэффициент перевеса покупок над продажами. Цены в валюте "
            "котировки, объёмы в базовой валюте. Используйте, чтобы оценить "
            "ликвидность перед расчётом сделки. Пример: symbol='BTCUSDT', "
            "depth=20."
        ),
        "tool.quote_market_order.description": (
            "Рассчитывает рыночную заявку по текущему стакану Bybit: среднюю "
            "цену исполнения (VWAP), проскальзывание относительно лучшей цены, "
            "хватает ли глубины стакана и сколько уровней будет задействовано. "
            "Параметр 'amount' при покупке задаётся в валюте котировки (USDT), "
            "а при продаже — в базовых монетах, как обычно и описывают каждую "
            "сторону; чтобы задать иначе, передайте amount_unit. "
            "Проскальзывание приводится долей и в базисных пунктах и всегда "
            "положительно, когда исполнение хуже лучшей цены. Заявка не "
            "выставляется. Пример: symbol='BTCUSDT', side='buy', amount=5000."
        ),
        "tool.get_slippage_curve.description": (
            "Рассчитывает одну и ту же заявку для нескольких объёмов по "
            "одному срезу стакана — именно это нужно для таблицы "
            "проскальзывания: отдельные вызовы получили бы разные стаканы, и "
            "точки были бы несопоставимы. Возвращает по точке на каждый объём "
            "с VWAP, проскальзыванием в базисных пунктах, числом "
            "задействованных уровней и признаком полного исполнения. Пример: "
            "symbol='BTCUSDT', side='sell', amounts=[100, 1000, 10000]."
        ),
        "tool.check_order_constraints.description": (
            "Проверяет предполагаемую заявку по опубликованным правилам пары "
            "до отправки: минимальный и максимальный объём, минимальная и "
            "максимальная стоимость, точность объёма и шаг цены. Возвращает "
            "valid=true с пустым списком нарушений либо перечень нарушенных "
            "правил с их лимитами. Это только проверка; на биржу ничего не "
            "отправляется. Пример: symbol='BTCUSDT', quantity=0.0001, "
            "price=95000."
        ),
        "tool.search_symbols.description": (
            "Ищет среди спотовых пар Bybit по символу, базовой или валюте "
            "котировки и возвращает правила торговли по каждой найденной паре. "
            "Используйте, если не уверены, что пара существует или в какой "
            "валюте она котируется: у одной монеты обычно есть пары к USDT, "
            "USDC и BTC. Пример: query='PEPE', quote_coin='USDT'."
        ),
        "param.symbol": (
            "Спотовая пара в нотации Bybit, базовая монета первой, например "
            "'BTCUSDT', 'ETHUSDT' или 'PEPEUSDC'. Регистр здесь не важен."
        ),
        "param.side": (
            "'buy' — исполнение по заявкам на продажу, 'sell' — по заявкам на "
            "покупку."
        ),
        "param.amount": (
            "Объём заявки. При покупке по умолчанию задаётся в валюте "
            "котировки (USDT), при продаже — в базовых монетах; чтобы задать "
            "иначе, передайте amount_unit."
        ),
        "param.amount_unit": (
            "'quote' задаёт объём тем, сколько USDT вы тратите или получаете; "
            "'base' — тем, сколько монет покупаете или продаёте. По умолчанию "
            "'quote' при покупке и 'base' при продаже, как обычно и описывают "
            "каждую сторону."
        ),
        "param.amounts": (
            "От двух до двенадцати объёмов заявки для расчёта по одному "
            "стакану, например [100, 1000, 10000]."
        ),
        "param.depth": (
            "Сколько уровней на сторону запросить и вернуть, от 1 до 1000. "
            "Bybit отдаёт только 1, 5, 25, 50, 100, 200, 500 и 1000 уровней, "
            "поэтому значение округляется вверх до ближайшего из них."
        ),
        "param.max_levels": (
            "До какой глубины просматривать стакан при расчёте, от 1 до 1000. "
            "Значение по умолчанию 200 покрывает большинство частных заявок; "
            "увеличьте для крупных."
        ),
        "param.quantity": "Объём заявки в базовых монетах, например 0,05 BTC.",
        "param.price": (
            "Необязательная предельная цена в валюте котировки. Проверяется по "
            "шагу цены пары."
        ),
        "param.query": (
            "Текст для поиска по символу или базовой монете, например 'PEPE'. "
            "Оставьте пустым, чтобы получить наиболее ликвидные пары."
        ),
        "param.quote_coin": (
            "Необязательный фильтр по валюте котировки, например 'USDT' или "
            "'USDC'."
        ),
        "param.limit": (
            "Сколько пар вернуть, от 1 до 100. По умолчанию 20."
        ),
        "err.empty_symbol": (
            "Пара не передана. Укажите символ Bybit, например 'BTCUSDT'."
        ),
        "err.invalid_symbol": (
            "«{symbol}» не является корректным именем пары. Используйте "
            "нотацию Bybit, например 'BTCUSDT' или 'ETHUSDC'."
        ),
        "err.unknown_symbol": (
            "Bybit не публикует спотовую пару «{symbol}». Вызовите "
            "search_symbols с названием монеты, чтобы найти точное имя пары."
        ),
        "err.invalid_side": (
            "«{side}» не является стороной заявки. Используйте 'buy' или "
            "'sell'."
        ),
        "err.empty_amount": (
            "Объём заявки не передан. Укажите число, например 1000."
        ),
        "err.invalid_amount": (
            "«{value}» не является корректным объёмом. Укажите положительное "
            "число, например 1000 или 0,05."
        ),
        "err.empty_amounts": (
            "Объёмы не переданы. Укажите список, например [100, 1000, 10000]."
        ),
        "err.too_many_amounts": (
            "Передано объёмов: {count}, а за один вызов можно рассчитать не "
            "более {limit}. Разбейте их на несколько вызовов."
        ),
        "err.invalid_amount_unit": (
            "«{value}» не является единицей объёма. Используйте 'quote' для "
            "USDT или 'base' для монет."
        ),
        "err.invalid_depth": (
            "{value} не является корректной глубиной. Укажите целое число "
            "уровней от 1 до {limit}."
        ),
        "err.invalid_max_levels": (
            "{value} не является корректной глубиной. Укажите целое число "
            "уровней от 1 до {limit}."
        ),
        "err.invalid_max_results": (
            "{value} не является корректным числом результатов. Укажите целое "
            "число от 1 до {limit}."
        ),
        "err.empty_quantity": (
            "Количество не передано. Укажите объём заявки в базовых монетах, "
            "например 0,05."
        ),
        "err.invalid_quantity": (
            "«{value}» не является корректным количеством. Укажите "
            "положительное число, например 0,05."
        ),
        "err.invalid_price": (
            "«{value}» не является корректной ценой. Укажите положительное "
            "число в валюте котировки или не передавайте параметр."
        ),
        "err.empty_book": (
            "Bybit вернул пустой стакан по паре {symbol}, поэтому цену "
            "рассчитать нельзя. Обычно это значит, что торги приостановлены; "
            "повторите попытку чуть позже."
        ),
        "err.timeout": "Bybit не ответил вовремя. Повторите попытку чуть позже.",
        "err.network_error": (
            "Не удалось связаться с Bybit. Проверьте соединение и повторите."
        ),
        "err.upstream_unavailable": (
            "Сервис рыночных данных Bybit временно недоступен. Повторите "
            "попытку позже."
        ),
        "err.upstream_rejected": (
            "Bybit отклонил запрос. Проверьте значения аргументов."
        ),
        "err.bad_payload": "Bybit вернул ответ неожиданного формата.",
        "err.missing_param": (
            "Bybit сообщил об отсутствии обязательного параметра — обычно это "
            "значит, что символ был пустым."
        ),
        "err.invalid_limit": (
            "Bybit отклонил запрошенную глубину. Этот сервер подгоняет глубину "
            "под поддерживаемое значение, поэтому повторите вызов и передайте "
            "сообщение, если ошибка сохранится."
        ),
        "issue.not_trading": (
            "Пара сообщает статус «{status}», то есть заявки не принимаются."
        ),
        "issue.min_quantity": (
            "Количество {value} меньше минимального объёма {minimum}."
        ),
        "issue.max_quantity": (
            "Количество {value} больше максимального объёма {maximum}."
        ),
        "issue.min_notional": (
            "Стоимость заявки {value} в валюте котировки меньше минимальной "
            "{minimum}."
        ),
        "issue.max_notional": (
            "Стоимость заявки {value} в валюте котировки больше максимальной "
            "{maximum}."
        ),
        "issue.tick_size": (
            "Цена {value} не кратна шагу цены {tick}."
        ),
        "issue.quantity_precision": (
            "В количестве {value} больше знаков после запятой, чем допускают "
            "{decimals} у этой пары."
        ),
        "msg.partial_fill": (
            "По полученным уровням удалось исполнить только {filled} из "
            "{amount}, поэтому этот VWAP относится к частичной заявке. "
            "Увеличьте max_levels для более глубокого стакана или разбейте "
            "заявку."
        ),
        "msg.no_matches": (
            "Ни одна спотовая пара не подходит под «{query}». Попробуйте "
            "тикер монеты или его часть, например 'PEPE'."
        ),
        "msg.no_issues": (
            "Заявка соответствует всем опубликованным правилам этой пары."
        ),
    },
}

_LOCALE_RE = re.compile(r"^([a-z]{2,3})")


def detect_locale(candidates: Iterable[str | None] | None = None) -> str:
    """Resolve the requested locale, defaulting to English.

    Accepts values such as ``ru_RU.UTF-8``, ``es-419`` or ``EN`` and reduces
    them to a supported two-letter code.
    """
    if candidates is None:
        candidates = (
            os.getenv("MCP_LOCALE"),
            os.getenv("LANGUAGE"),
            os.getenv("LANG"),
        )
    for raw in candidates:
        if not raw:
            continue
        match = _LOCALE_RE.match(raw.strip().lower())
        if match and match.group(1) in SUPPORTED_LOCALES:
            return match.group(1)
    return DEFAULT_LOCALE


class Locale:
    """Lookup helper that never raises: falls back to English, then to the key."""

    def __init__(self, code: str | None = None) -> None:
        if code in SUPPORTED_LOCALES:
            self.code = code
        elif code:
            # An explicit, unsupported code falls back to detection (then English).
            self.code = detect_locale((code,))
        else:
            # No explicit choice: honour MCP_LOCALE / LANGUAGE / LANG.
            self.code = detect_locale()
        self._table = MESSAGES[self.code]
        self._fallback = MESSAGES[DEFAULT_LOCALE]

    def t(self, key: str, **kwargs: object) -> str:
        template = self._table.get(key) or self._fallback.get(key) or key
        if not kwargs:
            return template
        try:
            return template.format(**kwargs)
        except (KeyError, IndexError):
            return template

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"Locale({self.code!r})"
