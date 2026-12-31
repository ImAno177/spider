pragma solidity 0.4.9;

contract LegacyFunctionKinds {
    address owner;
    uint total = 1;

    function LegacyFunctionKinds() {
        owner = msg.sender;
    }

    modifier onlyOwner() {
        if (msg.sender != owner) throw;
        _;
    }

    function() payable {
        total += msg.value;
    }

    function withdraw(uint amount) onlyOwner {
        if (!owner.send(amount)) throw;
    }

    function constantGetter() constant returns (uint) {
        return total;
    }
}
