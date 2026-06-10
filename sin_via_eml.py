"""sin(x) を eml 関数「だけ」で表現する。

    eml(x, y) = exp(x) - log(y)

許すのは eml・四則演算・整数定数・変数 x のみ。
exp, log, e, π, i といった関数・定数はすべて eml から構成する。
(注: i を作るには log を複素主値に解析接続する必要がある。
 実数の範囲の exp/log だけでは π にも i にも到達できないため)

構成:
  (1) 1      = eml(0, 1)                  ... e^0 - log 1 = 1
  (2) exp(z) = eml(z, 1)                  ... log 1 = 0
  (3) log(z) = eml(0, 1) - eml(0, z)      ... eml(0, z) = 1 - log z
  (4) -1     = eml(0, eml(2, 1))          ... eml(2,1) = e^2, 1 - log e^2 = -1
  (5) iπ     = log(-1)                    ... オイラーの等式 e^{iπ} = -1
             = eml(0, 1) - eml(0, eml(0, eml(2, 1)))
  (6) i      = exp(iπ/2) = eml(iπ/2, 1)
  (7) π      = (iπ) / i
  (8) sin(x) = (exp(ix) - exp(-ix)) / (2i)
             = ( eml(i·x, 1) - eml( eml(0, eml(2,1))·i·x, 1) ) / (2·i)
"""

import cmath
import math


def eml(x, y):
    """eml(x, y) = exp(x) - log(y)  (log は自然対数の複素主値)"""
    return cmath.exp(x) - cmath.log(y)


def sin_via_eml(x):
    # (4) -1 = eml(0, eml(2, 1))
    neg1 = eml(0, eml(2, 1))
    # (5) iπ = log(-1) = eml(0,1) - eml(0, -1)
    i_pi = eml(0, 1) - eml(0, neg1)
    # (6) i = exp(iπ/2) = eml(iπ/2, 1)
    i = eml(i_pi / 2, 1)
    # (8) sin x = (exp(ix) - exp(-ix)) / (2i)   ※ -ix は neg1·i·x で表す
    s = (eml(i * x, 1) - eml(neg1 * i * x, 1)) / (2 * i)
    return s.real  # 虚部は丸め誤差レベルなので実部を返す


if __name__ == "__main__":
    # 副産物: π そのものも eml だけで得られることの確認 (7)
    neg1 = eml(0, eml(2, 1))
    i_pi = eml(0, 1) - eml(0, neg1)
    i = eml(i_pi / 2, 1)
    pi_via_eml = (i_pi / i).real
    print(f"π (eml経由) = {pi_via_eml!r}  / math.pi = {math.pi!r}")
    print()

    print(f"{'x':>8} {'eml経由':>18} {'math.sin':>18} {'誤差':>12}")
    for x in [0.0, 0.5, 1.0, math.pi / 6, math.pi / 2, math.pi, 2.0, -1.3]:
        a = sin_via_eml(x)
        b = math.sin(x)
        print(f"{x:8.4f} {a:18.12f} {b:18.12f} {abs(a - b):12.2e}")
