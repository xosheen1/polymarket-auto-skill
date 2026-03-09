# Polymarket Auto Trading v5

Polymarket 自动交易系统，基于加密价格套利、近确定性市场和动量信号的全自动交易策略。

## 策略

- **全仓复利**: 95%资金单一仓位，结算后立即再投
- **只做短期**: ≤3天到期的市场，快速结算回收资金
- **清仓释放**: 自动卖出长期/亏损持仓，释放资金
- **加密价格套利**: 实时价格 vs 盘口定价找edge

## 信号引擎

1. **加密价格套利** - BTC/ETH/SOL等实时价格对比Polymarket盘口
2. **近确定性市场** - YES>0.93 或 YES<0.07，吃最后几个百分点
3. **动量信号** - 1小时价格变化>3%，跟随趋势

## 配置

编辑脚本顶部的配置项：

```python
PROXY_URL = "http://user:pass@your-proxy:port"
TG_TOKEN = "YOUR_TG_BOT_TOKEN"
TG_CHAT_ID = "YOUR_TG_CHAT_ID"
PRIVATE_KEY = "YOUR_PRIVATE_KEY"
WALLET = "YOUR_WALLET_ADDRESS"
```

## 依赖

```bash
pip install requests py_clob_client
```

## 用法

```bash
python polymarket_auto.py run 180    # 自动交易，180秒扫描间隔
python polymarket_auto.py report     # 生成报告
python polymarket_auto.py status     # 查看状态
python polymarket_auto.py scan       # 扫描信号
python polymarket_auto.py once       # 单次执行
python polymarket_auto.py cleanup    # 清理持仓
```

## 风控

- 亏损>20%自动止损
- 长期持仓(>7天到期且盈利<50%)自动卖出
- 持仓价值<$0.3自动清理
- 链上去重，不重复买入
